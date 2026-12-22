"""HTTP RangeでZIPの目次を読み、選択したレイヤー一式だけを取得する。"""

import io
import json
import re
import threading
import zipfile
import zlib
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

from qgis.core import QgsNetworkAccessManager
from qgis.PyQt.QtCore import QEventLoop, QObject, QTimer, QUrl, pyqtSignal, pyqtSlot
from qgis.PyQt.QtNetwork import QNetworkReply, QNetworkRequest

from . import local_storage, zip_scanner
from .local_storage import DownloadError, _check_canceled, _entry_parts

CHUNK_SIZE = local_storage.VALIDATION_CHUNK_SIZE
# 末尾はEnd of Central Directory・ZIP64ロケータ・多くの配布では中央ディレクトリまで
# 1往復で読める量を取る。項目のヘッダーなど小さな読み取りも同じ量を先読みする。
READ_AHEAD = 32 * 1024
# 一時的な配布サーバー障害では同じ範囲を再取得する。上限は範囲ごとで、
# データ全体の所要時間には上限を設けない。待機は1秒、2秒と延ばす。
RANGE_REQUEST_ATTEMPTS = 3
RETRY_DELAY_MS = 1000
RETRYABLE_HTTP_STATUSES = {502, 503, 504}
MANIFEST = "entries.json"
# 本体と一緒に取得する付属ファイルの拡張子。投影・文字コードはどの形式にも認める。
COMMON_SIDECARS = {".prj", ".qpj", ".cpg"}
SIDECARS = {
    ".shp": {
        ".shx",
        ".dbf",
        ".qix",
        ".sbn",
        ".sbx",
        ".fbn",
        ".fbx",
        ".ain",
        ".aih",
        ".ixs",
        ".mxs",
        ".atx",
        ".shp.xml",
    },
    ".gml": {".xsd", ".gfs"},
    ".xml": {".xsd", ".gfs"},
    ".csv": {".csvt"},
    **{
        suffix: {".tfw", ".tifw", ".wld", ".ige", ".aux", ".rrd"}
        for suffix in zip_scanner.RASTER_EXTENSIONS
    },
}
# 部分取得できない項目の理由。ブラウザと Processing で同じ文言を使う。
NESTED_ARCHIVE_REASON = "入れ子 ZIP の内部を読むには配布全体の取得が必要です。"
NOT_LAYER_REASON = "読み込み対象のレイヤーファイルを指定してください。"
VRT_REASON = "VRT は他のデータを参照するため、配布全体の取得が必要です。"


class _TransientError(DownloadError):
    """配布サーバーの一時的な障害。同じ範囲を取り直せば回復しうる。"""


class _RangeRequests(QObject):
    """通信オブジェクトはGUIスレッドで非同期に扱い、ワーカーへ値だけ返す。"""

    requested = pyqtSignal(object)

    def __init__(self):
        super().__init__()
        self.thread_id = threading.get_ident()
        self.active = {}
        self.requested.connect(self.start)

    @pyqtSlot(object)
    def start(self, job):
        def begin():
            try:
                _start_range_request(job)
            except Exception as exc:
                _finish(job, DownloadError(str(exc)))

        # GUIを止めずに待機する。待機中に取消されたジョブは開始時に破棄する。
        if job["delay_ms"]:
            QTimer.singleShot(job["delay_ms"], begin)
        else:
            begin()


_range_requests = _RangeRequests()


def _finish(job, error=None):
    """ジョブを終え、結果を待つ呼び出し側を起こす。"""
    if error is not None:
        job["error"] = error
    job["done"].set()
    if job["quit"] is not None:
        job["quit"]()


def _range_request(url, start, end, is_canceled, expected_size=None, validator=None):
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        raise DownloadError("配布URLはHTTPまたはHTTPSで指定してください。")
    retries, delay_ms = RANGE_REQUEST_ATTEMPTS - 1, 0
    while True:
        try:
            return _range_request_attempt(
                url, start, end, is_canceled, expected_size, validator, delay_ms
            )
        except _TransientError:
            if not retries:
                raise
            retries -= 1
            delay_ms = max(RETRY_DELAY_MS, delay_ms * 2)


def _range_request_attempt(
    url, start, end, is_canceled, expected_size, validator, delay_ms
):
    _check_canceled(is_canceled)
    job = {
        "args": (url, start, end, expected_size, validator),
        "canceled": threading.Event(),
        "done": threading.Event(),
        "quit": None,
        "result": None,
        "error": None,
        "delay_ms": delay_ms,
    }
    if threading.get_ident() == _range_requests.thread_id:
        # GUIから直接呼ぶ場合も、通信中はイベントを処理する。
        loop, timer = QEventLoop(), QTimer()

        def poll():
            if is_canceled():
                job["canceled"].set()
            if job["done"].is_set() or job["canceled"].is_set():
                loop.quit()

        timer.timeout.connect(poll)
        timer.start(local_storage.POLL_INTERVAL_MS)
        job["quit"] = loop.quit
        _range_requests.start(job)
        if not job["done"].is_set():
            loop.exec()
        timer.stop()
    else:
        _range_requests.requested.emit(job)
        # QGIS終了時はGUIがタスク終了を待つため、GUIの応答を待たず取消可能にする。
        while not job["done"].wait(local_storage.POLL_INTERVAL_MS / 1000):
            if is_canceled():
                job["canceled"].set()
                break
    _check_canceled(lambda: job["canceled"].is_set() or is_canceled())
    if job["error"] is not None:
        raise job["error"]
    return job["result"]


def _start_range_request(job):
    """200応答はヘッダー受信時に中止し、全体取得へフォールバックしない。"""
    if job["canceled"].is_set():
        _finish(job)
        return
    url, start, end, expected_size, validator = job["args"]
    request = QNetworkRequest(QUrl(url))
    request.setAttribute(
        QNetworkRequest.Attribute.RedirectPolicyAttribute,
        QNetworkRequest.RedirectPolicy.NoLessSafeRedirectPolicy,
    )
    request.setAttribute(
        QNetworkRequest.Attribute.CacheLoadControlAttribute,
        QNetworkRequest.CacheLoadControl.AlwaysNetwork,
    )
    request.setAttribute(
        QNetworkRequest.Attribute.AutoDeleteReplyOnFinishAttribute, False
    )
    request.setRawHeader(
        b"Range", f"bytes={'' if start is None else start}-{end}".encode()
    )
    request.setRawHeader(b"Accept-Encoding", b"identity")
    if validator:
        request.setRawHeader(b"If-Range", validator)
    reply = QgsNetworkAccessManager.instance().get(request)
    reply.setReadBufferSize(CHUNK_SIZE)
    errors, metadata = [], []
    data = bytearray()

    def fail(message, transient=False):
        if not errors:
            errors.append((_TransientError if transient else DownloadError)(message))
            reply.abort()

    def headers():
        status = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
        if status is None or 300 <= status < 400:
            return
        if status in {404, 410}:
            fail(
                f"配布元にファイルが見つかりません（HTTP {status}）。"
                "別の形式を選ぶか、公式サイトで配布状況を確認してください。"
            )
            return
        if status in RETRYABLE_HTTP_STATUSES:
            fail(
                f"配布サーバーで一時的なエラーが発生しました（HTTP {status}）。"
                "時間をおいて再試行してください。",
                transient=True,
            )
            return
        if status != 206:
            fail(
                f"配布元が部分取得に対応していないか、配布内容が変わりました（HTTP {status}）。"
                "右クリックから配布ファイル全体を取得できます。"
            )
            return
        match = re.fullmatch(
            rb"bytes (\d+)-(\d+)/(\d+)", bytes(reply.rawHeader(b"Content-Range"))
        )
        if not match:
            fail("部分取得の応答範囲を確認できません。")
            return
        first, last, total = map(int, match.groups())
        wanted_first = max(0, total - end) if start is None else start
        wanted_last = total - 1 if start is None else min(end, total - 1)
        if (first, last) != (wanted_first, wanted_last) or first > last:
            fail("部分取得で要求と異なる範囲が返されました。")
            return
        tag = bytes(reply.rawHeader(b"ETag"))
        if not tag or tag.startswith(b"W/"):
            tag = bytes(reply.rawHeader(b"Last-Modified"))
        if (expected_size is not None and total != expected_size) or (
            validator and tag != validator
        ):
            fail("取得中に配布ファイルが更新されました。ZIPを再読み込みしてください。")
            return
        if bytes(reply.rawHeader(b"Content-Encoding")) not in {b"", b"identity"}:
            fail("部分取得の応答がHTTP圧縮されています。")
            return
        metadata[:] = [first, last, total, tag]

    def read():
        if errors:
            return
        if not metadata:
            headers()
        if metadata and not errors:
            data.extend(bytes(reply.readAll()))
            if len(data) > metadata[1] - metadata[0] + 1:
                fail("部分取得で要求した量を超えるデータが返されました。")

    def finished():
        if job["done"].is_set():
            return
        try:
            read()
            if errors:
                job["error"] = errors[0]
            elif reply.error() != QNetworkReply.NetworkError.NoError:
                job["error"] = DownloadError(
                    f"ZIPの部分取得に失敗しました: {reply.errorString()}"
                )
            elif not metadata or len(data) != metadata[1] - metadata[0] + 1:
                job["error"] = DownloadError("ZIPの部分取得が途中で終了しました。")
            else:
                job["result"] = bytes(data), metadata[2], metadata[3]
        except Exception as exc:
            job["error"] = DownloadError(str(exc))
        finally:
            timer.stop()
            reply.deleteLater()
            timer.deleteLater()
            _range_requests.active.pop(id(job), None)
            _finish(job)

    timer = QTimer()
    timer.timeout.connect(lambda: reply.abort() if job["canceled"].is_set() else None)
    timer.start(local_storage.POLL_INTERVAL_MS)
    _range_requests.active[id(job)] = (reply, timer)
    reply.metaDataChanged.connect(headers)
    reply.readyRead.connect(read)
    reply.finished.connect(finished)
    if reply.isFinished():
        finished()


class RangeReader(io.RawIOBase):
    """zipfileが要求した範囲だけを読み込むseek可能なHTTPファイル。"""

    def __init__(self, url, is_canceled):
        self.url, self.is_canceled = url, is_canceled
        self.cache, self.size, self.validator = _range_request(
            url, None, READ_AHEAD, is_canceled
        )
        self.cache_start = self.size - len(self.cache)
        self.position = 0

    def seekable(self):
        return True

    def readable(self):
        return True

    def tell(self):
        return self.position

    def seek(self, offset, whence=io.SEEK_SET):
        position = (
            offset
            + {io.SEEK_SET: 0, io.SEEK_CUR: self.position, io.SEEK_END: self.size}[
                whence
            ]
        )
        if position < 0:
            raise OSError("ZIPの読み取り位置が不正です。")
        self.position = position
        return position

    def read(self, size=-1):
        _check_canceled(self.is_canceled)
        end = self.size if size < 0 else min(self.size, self.position + size)
        result = bytearray()
        while self.position < end:
            if (
                not self.cache_start
                <= self.position
                < self.cache_start + len(self.cache)
            ):
                self._fetch(self.position, end)
            offset = self.position - self.cache_start
            chunk = self.cache[offset : offset + end - self.position]
            result.extend(chunk)
            self.position += len(chunk)
        return bytes(result)

    def _fetch(self, start, end):
        """小さな読み取りは先読みし、大きな読み取りは1往復の上限まで取る。"""
        stop = min(self.size, start + CHUNK_SIZE, max(end, start + READ_AHEAD))
        self.cache, _, _ = _range_request(
            self.url, start, stop - 1, self.is_canceled, self.size, self.validator
        )
        self.cache_start = start


def _entries(archive):
    entries, folded = {}, set()
    for entry in archive.infolist():
        parts = _entry_parts(entry)
        if not parts or entry.is_dir() or entry.filename.endswith("\\"):
            continue
        name = "/".join(parts)
        if name.casefold() in folded:
            raise DownloadError(f"ZIP内のファイル名が重複しています: {name}")
        folded.add(name.casefold())
        entries[name] = entry
    return entries


def _saved_root(url, directory):
    """保存先が使える場合だけ、この配布の保存フォルダを返す。"""
    if not directory or not Path(directory).is_dir():
        return None
    return local_storage._destination(url, directory).parent


def _validate_member(member):
    # ブラウザや保存済み目次の名前はすでにUnicodeに復号済み。
    entry = zipfile.ZipInfo(member)
    entry.flag_bits |= 0x800
    parts = _entry_parts(entry)
    if not parts or "/".join(parts) != member:
        raise DownloadError("ZIP内のファイル指定が不正です。")


def saved_member(url, member, directory):
    """Processingの全体保存と、ブラウザの選択保存を通信せず再利用する。"""
    _validate_member(member)
    root = _saved_root(url, directory)
    if root is None:
        return None
    path = root / member
    if not path.is_file():
        return None
    if local_storage.is_complete(root):
        return str(path)
    manifest = _read_manifest(root)
    if member in manifest.get("saved", []):
        try:
            names = related_members(member, manifest["entries"])
            if all((root / name).is_file() for name in names):
                return str(path)
        except DownloadError:
            pass
    return None


def _read_manifest(root):
    try:
        manifest = json.loads(
            (local_storage._metadata(root) / MANIFEST).read_text(encoding="utf-8")
        )
        if not isinstance(manifest, dict):
            return {}
        for key in ("entries", "saved"):
            names = manifest.get(key)
            if not isinstance(names, list) or not all(
                isinstance(name, str) for name in names
            ):
                return {}
            for name in names:
                _validate_member(name)
        return manifest
    except (OSError, ValueError, DownloadError):
        return {}


def list_members(url, directory="", is_canceled=None):
    is_canceled = is_canceled or (lambda: False)
    root = _saved_root(url, directory)
    if root is not None:
        if local_storage.is_complete(root):
            return zip_scanner.list_entries_recursive(str(root))
        manifest = _read_manifest(root)
        if manifest:
            return manifest["entries"]
    try:
        with (
            RangeReader(url, is_canceled) as reader,
            zipfile.ZipFile(reader) as archive,
        ):
            return list(_entries(archive))
    except (OSError, zipfile.BadZipFile, NotImplementedError) as exc:
        raise DownloadError(f"ZIPの一覧を読み込めません: {exc}") from exc


def related_members(member, names):
    """同名・同フォルダの付属ファイルを選択。別レイヤーの本体は含めない。"""
    path = PurePosixPath(member)
    suffix = path.suffix.lower()
    if member not in names:
        raise DownloadError(f"ZIP内のファイルが見つかりません: {member}")
    if suffix == ".vrt":
        raise DownloadError(VRT_REASON)
    suffixes = {suffix} | COMMON_SIDECARS | SIDECARS.get(suffix, set())
    wanted = {path.stem.casefold() + extra for extra in suffixes}
    wanted |= {path.name.casefold() + extra for extra in (".aux.xml", ".ovr")}
    result = [
        name
        for name in names
        if PurePosixPath(name).parent == path.parent
        and PurePosixPath(name).name.casefold() in wanted
    ]
    # GMLのスキーマは別名・別フォルダで共有されることもある。
    if suffix in {".gml", ".xml"}:
        result.extend(
            name
            for name in names
            if name.lower().endswith(".xsd") and name not in result
        )
    if suffix == ".shp":
        available = {PurePosixPath(name).suffix.lower() for name in result}
        if not {".shp", ".shx", ".dbf"}.issubset(available):
            raise DownloadError(
                "シェイプファイルの .shp・.shx・.dbf が揃っていません。"
            )
    return result


def unavailable_reason(member, names=None):
    """部分取得できない理由。空文字なら取得できる。

    names（目次）を渡したときは、付属ファイルが揃っているかも確かめる。
    """
    if zip_scanner.is_archive(member):
        return NESTED_ARCHIVE_REASON
    if not zip_scanner.is_layer_file(member):
        return NOT_LAYER_REASON
    if PurePosixPath(member).suffix.lower() == ".vrt":
        return VRT_REASON
    if names is not None:
        try:
            related_members(member, names)
        except DownloadError as exc:
            return str(exc)
    return ""


def ensure_member(url, member, directory, is_canceled=None, progress=None):
    """選択した一式をステージングで検証してから確定する。失敗時は再利用しない。"""
    is_canceled = is_canceled or (lambda: False)
    progress = progress or (lambda value: None)
    _check_canceled(is_canceled)
    existing = saved_member(url, member, directory)
    if existing:
        return existing
    root = local_storage._destination(url, directory).parent
    try:
        with local_storage._distribution_lock(root, is_canceled):
            existing = saved_member(url, member, directory)
            if existing:
                return existing
            with local_storage._staging(root) as staging:
                files = Path(staging) / "files"
                files.mkdir()
                with (
                    RangeReader(url, is_canceled) as reader,
                    zipfile.ZipFile(reader) as archive,
                ):
                    entries = _entries(archive)
                    selected = related_members(member, entries)
                    total = sum(entries[name].file_size for name in selected)
                    written = 0

                    def report(count):
                        nonlocal written
                        written += count
                        progress(written * 100 / max(total, 1))

                    for name in selected:
                        _check_canceled(is_canceled)
                        local_storage._write_entry(
                            archive, entries[name], files / name, is_canceled, report
                        )
                    saved = set(_read_manifest(root).get("saved", []))
                    saved.add(member)
                    manifest = {"entries": list(entries), "saved": sorted(saved)}
                local_storage._publish_files(
                    files,
                    root,
                    local_storage._metadata(root) / MANIFEST,
                    json.dumps(manifest, ensure_ascii=False),
                    is_canceled,
                )
        return str(root / member)
    except (
        OSError,
        zipfile.BadZipFile,
        zlib.error,
        RuntimeError,
        NotImplementedError,
    ) as exc:
        raise DownloadError(f"ZIP内のファイルを取得できません: {exc}") from exc


def obtain_member(
    url, member, directory, temporary=None, is_canceled=None, progress=None
):
    """選択した一式を取得する。ワーカーから使用する。

    temporary（一時ディレクトリのパス）を渡したときは、保存先の選択済み・全体保存の
    データを通信なしで再利用し、なければ一時ディレクトリへ取得する。
    """
    saved = saved_member(url, member, directory) if temporary else None
    return saved or ensure_member(
        url, member, temporary or directory, is_canceled, progress
    )
