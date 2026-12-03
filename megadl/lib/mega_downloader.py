# Copyright (c) 2021 - Present partiallywritten
# Turbo Multi-Connection MEGA Stream Downloader with On-the-Fly Parallel AES-CTR Decryption

import os
import time
import asyncio
import logging
from typing import Callable, Optional, Dict, Any, List
import aiohttp

from megadl.helpers.crypt import create_ctr_cipher

logger = logging.getLogger(__name__)


class MegaDownloader:
    """
    High-Performance MEGA Downloader:
    - Multi-Connection Turbo: Downloads large files using up to 4 parallel HTTP streams
    - On-the-Fly AES-128 CTR stream decryption
    - Optimized TCP buffer and chunk sizing for maximum download speeds
    - Real-time speed and ETA calculation
    """

    API_URL = "https://g.api.mega.co.nz/cs"
    CHUNK_SIZE = 1024 * 1024  # 1 MB chunk read for low overhead and high network throughput
    SOCKET_BUF_SIZE = 2 * 1024 * 1024  # 2 MB socket read buffer
    NUM_WORKERS = 4  # 4 concurrent streams for files >= 12 MB
    MIN_PARALLEL_SIZE = 12 * 1024 * 1024  # 12 MB threshold for parallel downloading

    @classmethod
    async def download_node(
        cls,
        node: Dict[str, Any],
        dest_dir: str,
        progress_callback: Optional[Callable] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> str:
        """
        Download a file node from a public folder or file link at maximum speed.
        """
        os.makedirs(dest_dir, exist_ok=True)
        file_name = node.get("n", "downloaded_file.bin")
        file_size = node.get("s", 0)
        k = node.get("k")
        iv = node.get("iv")
        node_handle = node.get("h")
        root_folder_id = node.get("root_folder_id")
        file_id = node.get("file_id")

        dest_path = os.path.join(dest_dir, file_name)

        # 1. Fetch direct download URL from MEGA API
        connector = aiohttp.TCPConnector(
            limit=0,
            ttl_dns_cache=300,
            enable_cleanup_closed=True,
            force_close=False,
        )
        timeout = aiohttp.ClientTimeout(total=None, connect=45, sock_read=60)

        async with aiohttp.ClientSession(
            connector=connector,
            timeout=timeout,
            read_bufsize=cls.SOCKET_BUF_SIZE,
        ) as session:
            if root_folder_id:
                params = {"id": int(time.time()), "n": root_folder_id}
                payload = [{"a": "g", "g": 1, "ssl": 2, "n": node_handle}]
            else:
                params = {"id": int(time.time())}
                payload = [{"a": "g", "g": 1, "ssl": 2, "p": file_id or node_handle}]

            async with session.post(cls.API_URL, params=params, json=payload) as resp:
                data = await resp.json()

            if isinstance(data, list) and isinstance(data[0], int) and data[0] < 0:
                code = data[0]
                if code == -17:
                    raise RuntimeError("MEGA download quota exceeded! Please wait or use another IP.")
                elif code == -9:
                    raise FileNotFoundError("The requested file was not found on MEGA.")
                else:
                    raise RuntimeError(f"MEGA API error during download request: {code}")

            if not data or not isinstance(data, list) or "g" not in data[0]:
                raise RuntimeError("Failed to obtain direct download link from MEGA.")

            direct_url = data[0]["g"]
            actual_size = data[0].get("s", file_size)

            # Check if file is suitable for Turbo Multi-Connection Download
            if actual_size >= cls.MIN_PARALLEL_SIZE:
                try:
                    await cls._download_parallel(
                        session=session,
                        direct_url=direct_url,
                        dest_path=dest_path,
                        file_size=actual_size,
                        k=k,
                        iv=iv,
                        file_name=file_name,
                        progress_callback=progress_callback,
                        cancel_check=cancel_check,
                    )
                    return dest_path
                except Exception as e:
                    logger.warning(f"Parallel download failed, falling back to sequential stream: {e}")
                    if os.path.exists(dest_path):
                        os.remove(dest_path)

            # Fallback or smaller file: High-Speed Single Stream
            await cls._download_single_stream(
                session=session,
                direct_url=direct_url,
                dest_path=dest_path,
                file_size=actual_size,
                k=k,
                iv=iv,
                file_name=file_name,
                progress_callback=progress_callback,
                cancel_check=cancel_check,
            )

        return dest_path

    @classmethod
    async def _download_parallel(
        cls,
        session: aiohttp.ClientSession,
        direct_url: str,
        dest_path: str,
        file_size: int,
        k: tuple,
        iv: tuple,
        file_name: str,
        progress_callback: Optional[Callable],
        cancel_check: Optional[Callable[[], bool]],
    ):
        """
        Downloads a file using multiple concurrent HTTP Range requests with parallel AES-CTR decryption.
        """
        # Pre-allocate file on disk
        with open(dest_path, "wb") as f:
            f.truncate(file_size)

        num_workers = cls.NUM_WORKERS
        # Each part must align to 16 bytes for AES block boundary
        raw_part = file_size // num_workers
        part_size = max(16, (raw_part // 16) * 16)

        open_flags = os.O_RDWR | (os.O_BINARY if hasattr(os, "O_BINARY") else 0)
        fd = os.open(dest_path, open_flags)
        write_lock = asyncio.Lock()

        # Shared progress counters
        downloaded_bytes = 0
        start_time = time.time()
        last_update_time = [start_time]

        async def worker(worker_idx: int, start_offset: int, end_offset: int):
            nonlocal downloaded_bytes
            headers = {"Range": f"bytes={start_offset}-{end_offset}"}
            block_offset = start_offset // 16
            cipher = create_ctr_cipher(k, iv, initial_block=block_offset)

            async with session.get(direct_url, headers=headers) as resp:
                if resp.status not in (200, 206):
                    raise RuntimeError(f"HTTP Range failed with status {resp.status}")

                current_write_pos = start_offset
                while True:
                    if cancel_check and cancel_check():
                        raise asyncio.CancelledError("Download cancelled.")

                    chunk = await resp.content.read(cls.CHUNK_SIZE)
                    if not chunk:
                        break

                    decrypted = cipher.decrypt(chunk)

                    # Thread-safe write to designated file offset
                    if hasattr(os, "pwrite"):
                        os.pwrite(fd, decrypted, current_write_pos)
                    else:
                        async with write_lock:
                            os.lseek(fd, current_write_pos, os.SEEK_SET)
                            os.write(fd, decrypted)

                    chunk_len = len(chunk)
                    current_write_pos += chunk_len
                    downloaded_bytes += chunk_len

                    # Progress update
                    now = time.time()
                    if progress_callback and (now - last_update_time[0] >= 3.0 or downloaded_bytes >= file_size):
                        last_update_time[0] = now
                        diff = max(now - start_time, 0.001)
                        speed = downloaded_bytes / diff
                        eta = (file_size - downloaded_bytes) / speed if speed > 0 else 0
                        try:
                            await progress_callback(
                                downloaded=downloaded_bytes,
                                total=file_size,
                                speed=speed,
                                eta=eta,
                                filename=file_name,
                            )
                        except Exception:
                            pass

        tasks = []
        try:
            for i in range(num_workers):
                p_start = i * part_size
                p_end = (file_size - 1) if i == num_workers - 1 else ((i + 1) * part_size - 1)
                tasks.append(asyncio.create_task(worker(i, p_start, p_end)))

            await asyncio.gather(*tasks)
        finally:
            os.close(fd)

    @classmethod
    async def _download_single_stream(
        cls,
        session: aiohttp.ClientSession,
        direct_url: str,
        dest_path: str,
        file_size: int,
        k: tuple,
        iv: tuple,
        file_name: str,
        progress_callback: Optional[Callable],
        cancel_check: Optional[Callable[[], bool]],
    ):
        """
        Fast single-stream download with large socket read and disk buffers.
        """
        cipher = create_ctr_cipher(k, iv)
        start_time = time.time()
        last_edit_time = start_time
        downloaded = 0

        # 4 MB disk buffer for high-speed writes
        with open(dest_path, "wb", buffering=4 * 1024 * 1024) as outfile:
            async with session.get(direct_url) as stream_resp:
                if stream_resp.status != 200:
                    raise RuntimeError(f"Download stream returned HTTP status {stream_resp.status}")

                while True:
                    if cancel_check and cancel_check():
                        outfile.close()
                        if os.path.exists(dest_path):
                            os.remove(dest_path)
                        raise asyncio.CancelledError("Download cancelled by user.")

                    chunk = await stream_resp.content.read(cls.CHUNK_SIZE)
                    if not chunk:
                        break

                    decrypted_chunk = cipher.decrypt(chunk)
                    outfile.write(decrypted_chunk)
                    downloaded += len(chunk)

                    now = time.time()
                    if progress_callback and (now - last_edit_time >= 3.0 or downloaded >= file_size):
                        last_edit_time = now
                        diff = max(now - start_time, 0.001)
                        speed = downloaded / diff
                        eta = (file_size - downloaded) / speed if speed > 0 else 0
                        try:
                            await progress_callback(
                                downloaded=downloaded,
                                total=file_size,
                                speed=speed,
                                eta=eta,
                                filename=file_name,
                            )
                        except Exception:
                            pass
