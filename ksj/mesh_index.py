"""配布メッシュの索引と、地物アクションからのデータ読み込み。"""

import json
from functools import partial
from os.path import commonpath
from pathlib import Path

from osgeo import gdal
from qgis import utils
from qgis.core import (
    Qgis,
    QgsApplication,
    QgsFillSymbol,
    QgsPalLayerSettings,
    QgsProject,
    QgsProviderRegistry,
    QgsRasterLayer,
    QgsTask,
    QgsTextBufferSettings,
    QgsTextFormat,
    QgsVectorLayer,
    QgsVectorLayerSimpleLabeling,
)
from qgis.gui import QgsGui, QgsMapLayerAction
from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QColor
from qgis.PyQt.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QInputDialog,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QVBoxLayout,
)

from . import (
    catalog,
    encoding_check,
    kumoy_upload,
    local_storage,
    remote_zip,
    survey,
    temporary_files,
    zip_scanner,
)
from .messages import log_message, main_window, notify

INDEX_PROPERTY = "ksj/mesh_index"
INDEX_FILENAME = "ksj-mesh.geojson"
RESOURCE_PROPERTY = "ksj/resource_url"
_pending = {}
ALREADY_ADDED_MESSAGE = "この配布ファイルは追加済みです。"
MESH_ACTION_NAME = "このメッシュのデータを追加"
# layersWillBeRemoved はレイヤーIDとレイヤー本体の2通りがあり、後者を選ぶ。
LAYERS_SIGNAL = "QList<QgsMapLayer*>"


def is_index_layer(layer):
    return isinstance(layer, QgsVectorLayer) and bool(
        layer.customProperty(INDEX_PROPERTY, False)
    )


class MeshIndexAction(QgsMapLayerAction):
    """プラグインの有効期間だけ登録し、索引にスクリプトを埋め込まずに実行する。"""

    def __init__(self):
        super().__init__(
            MESH_ACTION_NAME, None, targets=Qgis.MapLayerActionTarget.SingleFeature
        )
        self.triggeredForFeatureV2.connect(self._load_mesh)

    def canRunUsingLayer(self, layer, context=None):
        # QGISは旧シグネチャとcontext付きの両方を呼ぶ。処理は後者だけで許可する。
        return context is not None and is_index_layer(layer)

    def register(self):
        QgsGui.mapLayerActionRegistry().addMapLayerAction(self)
        project = QgsProject.instance()
        project.layersAdded.connect(self._set_default_actions)
        project.layersWillBeRemoved[LAYERS_SIGNAL].connect(self._clear_default_actions)
        self._set_default_actions(project.mapLayers().values())

    def unregister(self):
        project = QgsProject.instance()
        project.layersAdded.disconnect(self._set_default_actions)
        project.layersWillBeRemoved[LAYERS_SIGNAL].disconnect(
            self._clear_default_actions
        )
        QgsGui.mapLayerActionRegistry().removeMapLayerAction(self)
        self.deleteLater()

    def _set_default_actions(self, layers):
        registry = QgsGui.mapLayerActionRegistry()
        for layer in layers:
            if is_index_layer(layer):
                registry.setDefaultActionForLayer(layer, self)

    def _clear_default_actions(self, layers):
        # レジストリは削除されたレイヤーの既定アクションを自動で解除しない。
        registry = QgsGui.mapLayerActionRegistry()
        for layer in layers:
            if registry.defaultActionForLayer(layer) is self:
                registry.setDefaultActionForLayer(layer, None)

    def _load_mesh(self, layer, feature, context):
        if is_index_layer(layer):
            load_mesh(layer.id(), feature.id())


def mesh_groups(resources):
    groups = {}
    for resource in resources:
        if resource.get("mesh_members"):
            # 全国索引では同じZIPが多数の地物に現れる。目次全体やZIP全体の容量を複製しない。
            record = {
                key: resource[key]
                for key in (
                    "url",
                    "filename",
                    "region",
                    "year",
                    "format",
                    "resource_id",
                )
                if key in resource
            }
            for code, member in resource["mesh_members"].items():
                groups.setdefault(code, {})[resource["url"]] = {
                    **record,
                    "member": member,
                }
            continue
        code = catalog.mesh_code(resource)
        if code:
            groups.setdefault(code, {}).setdefault(resource["url"], resource)
    return {code: list(records.values()) for code, records in groups.items()}


def mesh_feature(code, records):
    """2次メッシュは1次を南西から北・東へそれぞれ8等分する。"""
    west, south = 100 + int(code[2:4]), int(code[:2]) * 2 / 3
    width, height = 1, 2 / 3
    if len(code) == 6:
        width /= 8
        height /= 8
        south += int(code[4]) * height
        west += int(code[5]) * width
    east, north = west + width, south + height
    return {
        "type": "Feature",
        "properties": {
            "mesh_code": code,
            "file_count": len(records),
            "resources": json.dumps(records, ensure_ascii=False),
        },
        "geometry": {
            "type": "Polygon",
            "coordinates": [
                [
                    [west, south],
                    [east, south],
                    [east, north],
                    [west, north],
                    [west, south],
                ]
            ],
        },
    }


def style_index_layer(layer):
    """枠線とメッシュ番号だけを描いて背景地図を隠さず、索引である旨を説明に残す。"""
    layer.renderer().setSymbol(
        QgsFillSymbol.createSimple(
            {
                "color": "0,0,0,0",
                "outline_color": "36,122,175,255",
                "outline_width": "0.4",
            }
        )
    )
    label = QgsPalLayerSettings()
    label.fieldName = "mesh_code"
    text_format = QgsTextFormat()
    text_format.setSize(10)
    text_format.setColor(QColor("#154c70"))
    buffer = QgsTextBufferSettings()
    buffer.setEnabled(True)
    buffer.setSize(0.8)
    buffer.setColor(QColor("white"))
    text_format.setBuffer(buffer)
    label.setFormat(text_format)
    layer.setLabeling(QgsVectorLayerSimpleLabeling(label))
    layer.setLabelsEnabled(True)
    layer.setDisplayExpression('"mesh_code"')
    metadata = layer.metadata()
    metadata.setAbstract(
        "収録されているメッシュの位置を示す索引です。地物アクションでクリックしてデータを追加できます。"
        "範囲は世界測地系の概略位置です。旧日本測地系の配布データの厳密な境界とは異なります。"
    )
    layer.setMetadata(metadata)


def create_mesh_index(title, resources, *, output_path=None):
    """索引を作成する。大きなGeoJSONはURIに直接入れるとプロジェクト保存が遅くなる。"""
    features = [
        mesh_feature(code, records) for code, records in mesh_groups(resources).items()
    ]
    if not features:
        raise ValueError("メッシュ番号を持つ配布ファイルがありません。")
    source = json.dumps(
        {"type": "FeatureCollection", "features": features},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    if output_path is not None:
        Path(output_path).write_text(source, encoding="utf-8")
        source = output_path
    options = QgsVectorLayer.LayerOptions()
    options.forceReadOnly = True
    layer = QgsVectorLayer(source, f"{title} — メッシュ索引", "ogr", options)
    if not layer.isValid():
        raise ValueError("メッシュ索引を作成できませんでした。")
    layer.setCustomProperty(INDEX_PROPERTY, True)
    style_index_layer(layer)
    return layer


def add_mesh_index(title, resources):
    """2次メッシュはプロジェクト添付ファイルにし、索引削除時の片付けもQGISに任せる。"""
    project = QgsProject.instance()
    attachment = None
    try:
        if any(resource.get("mesh_members") for resource in resources):
            attachment = project.createAttachedFile(INDEX_FILENAME)
        layer = create_mesh_index(title, resources, output_path=attachment)
    except (OSError, ValueError) as exc:
        if attachment:
            project.removeAttachedFile(attachment)
        notify(str(exc), warning=True)
        return None
    project.addMapLayer(layer)
    if utils.iface is not None:
        utils.iface.setActiveLayer(layer)
        utils.iface.actionFeatureAction().trigger()
    notify(
        "メッシュ索引を追加しました。地物アクションで欲しいメッシュをクリックしてください。"
    )
    return layer


def choose_resource(resources, code):
    if len(resources) == 1:
        return resources[0]
    # 同じ形式でも測地系・河川などが違う配布を省略しない。
    if resources[0].get("member"):
        # 同じ区画の形式を選ぶときは Shapefile を先頭にする。
        resources = sorted(
            resources, key=lambda r: not r.get("member", "").lower().endswith(".shp")
        )
    labels = []
    for i, resource in enumerate(resources, 1):
        region = (
            f"{resource['region']} ｜ "
            if resource.get("member") and resource.get("region")
            else ""
        )
        labels.append(f"{i}. {region}{catalog.resource_label(resource)}")
    parent = main_window()
    choice, accepted = QInputDialog.getItem(
        parent,
        f"メッシュ {code} のデータ",
        "追加する配布ファイルを選択",
        labels,
        0,
        False,
    )
    return resources[labels.index(choice)] if accepted else None


def scan_resource(task, url, directory, temporary=None, *, member=None):
    """ワーカーで取得・展開し、通常ファイルのパスをGUIへ戻す。

    temporary（一時ディレクトリのパス）を渡すと、保存先に完成済みデータがある
    場合だけそれを使い、なければ一時ディレクトリへ取得する。
    """
    suffix = zip_scanner.download_suffix(url)
    if suffix not in zip_scanner.SUPPORTED_EXTENSIONS:
        raise ValueError(
            "この形式は直接読み込めません。ブラウザから原本をダウンロードしてください。"
        )
    if member:
        local_path = remote_zip.obtain_member(
            url, member, directory, temporary, task.isCanceled, task.setProgress
        )
    else:
        local_path = local_storage.obtain_local_data(
            url, directory, temporary, task.isCanceled, task.setProgress
        )
    if suffix == ".zip" and not member:
        root = Path(local_path)
        entries = [root / name for name in zip_scanner.supported_entries(local_path)]
    else:
        entries = [Path(local_path)]
    result, failed = [], []
    for entry in entries:
        if task.isCanceled():
            return None
        source = zip_scanner.layer_source(entry)
        if zip_scanner.provider_key(entry) == "gdal":
            result.append(("gdal", source, entry.name))
            continue
        try:
            dataset = gdal.OpenEx(source, gdal.OF_VECTOR)
        except RuntimeError:
            # 他プラグインの gdal.UseExceptions() に動作を左右されないようにする。
            dataset = None
        if dataset is None:
            failed.append(entry.name)
            continue
        for index in range(dataset.GetLayerCount()):
            result.append(("ogr", source, dataset.GetLayerByIndex(index).GetName()))
        dataset = None  # GDALデータセットを即時解放する。
    if task.isCanceled():
        return None
    if not result:
        if member and Path(member).suffix.lower() in {".xml", ".gml"}:
            raise ValueError(
                "このGMLは直接読み込めません。同じメッシュのシェープ形式またはGeoJSON形式を選んでください。"
            )
        raise ValueError(
            "直接読み込めるレイヤーがありません。ブラウザから配布ファイルを確認してください。"
        )
    return {"layers": result, "failed": failed}


def loaded_sources(url):
    """この配布ファイルから追加済みで、まだ有効なレイヤーのデータソース。"""
    return {
        layer.source()
        for layer in QgsProject.instance().mapLayers().values()
        if layer.isValid() and layer.customProperty(RESOURCE_PROPERTY) == url
    }


def choose_layers(layers):
    """ファイル形式と同名ファイルの場所を示し、チェックしたレイヤーだけを返す。"""
    dialog = QDialog(main_window())
    dialog.setObjectName("ksj-mesh-layers")
    dialog.setWindowTitle("追加するレイヤーを選択")
    layout = QVBoxLayout(dialog)
    layout.addWidget(
        QLabel("追加するレイヤーにチェックを入れてください（複数選択可）。")
    )
    listing = QListWidget(dialog)
    root = commonpath([Path(path).parent for _, path, _, _ in layers])
    for _, path, name, _ in layers:
        relative = Path(path).relative_to(root).as_posix()
        item = QListWidgetItem(f"{name} ｜ {relative}", listing)
        item.setToolTip(path)
        item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
        item.setCheckState(Qt.CheckState.Unchecked)
    layout.addWidget(listing)
    buttons = QDialogButtonBox(
        QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
    )
    add_button = buttons.button(QDialogButtonBox.StandardButton.Ok)
    add_button.setText("選択したレイヤーを追加")
    add_button.setEnabled(False)
    buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("キャンセル")
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    layout.addWidget(buttons)

    def checked_layers():
        return [
            layer
            for row, layer in enumerate(layers)
            if listing.item(row).checkState() == Qt.CheckState.Checked
        ]

    listing.itemChanged.connect(lambda: add_button.setEnabled(bool(checked_layers())))
    dialog.resize(680, 360)
    accepted = dialog.exec() == QDialog.DialogCode.Accepted
    selected = checked_layers() if accepted else []
    dialog.deleteLater()
    return selected


def _is_current(task, layer_id, url):
    """この結果を反映してよいか。取り消し・索引の削除・アンロードの後は捨てる。"""
    return (
        _pending.get(url) is task
        and not task.isCanceled()
        and QgsProject.instance().mapLayer(layer_id) is not None
    )


def _show_mesh_error(target, reason):
    """メッシュを追加できなかった理由を、利用者が閉じるまで表示する。"""
    message = f"{target}を追加できませんでした。"
    log_message(f"{message} {reason}", warning=True)
    parent = main_window()
    if parent is None:
        return
    dialog = QMessageBox(parent)
    dialog.setWindowTitle("国土数値情報ブラウザ")
    dialog.setIcon(QMessageBox.Icon.Warning)
    dialog.setTextFormat(Qt.TextFormat.PlainText)
    dialog.setText(message)
    dialog.setInformativeText(reason)
    dialog.setStandardButtons(QMessageBox.StandardButton.Ok)
    dialog.exec()
    dialog.deleteLater()


def finish_loading(
    task,
    layer_id,
    url,
    exception,
    result=None,
    mode="save",
    workspace=None,
    target="メッシュのデータ",
):
    """完了処理を行い、例外時もこのタスクの待機状態を解除する。"""
    try:
        _finish_loading(task, layer_id, url, exception, result, mode, workspace, target)
    finally:
        if _pending.get(url) is task:
            _pending.pop(url)


def _notify_failed(failed):
    notify(f"読み込み失敗: {', '.join(failed)}", warning=True)


def _finish_loading(task, layer_id, url, exception, result, mode, workspace, target):
    """レイヤーを追加する。一時ディレクトリは、レイヤーへ寿命を委ねなければ削除する。"""
    try:
        if not _is_current(task, layer_id, url):
            return
        if isinstance(exception, local_storage.DownloadCanceled):
            return
        if exception is not None:
            _show_mesh_error(target, str(exception))
            return
        if result is None:
            return
        ogr = QgsProviderRegistry.instance().providerMetadata("ogr")
        # 一時ディレクトリはパスが毎回変わるため、追加済みの除外は保存方式だけで行う。
        present = loaded_sources(url) if mode == "save" else set()
        candidates, sources = [], []
        for provider, path, name in result["layers"]:
            if provider == "ogr":
                uri = ogr.encodeUri({"path": path, "layerName": name})
            else:
                uri = path
            sources.append(uri)
            if uri not in present:
                candidates.append((provider, path, name, uri))
        if not candidates:
            if result["failed"]:
                _notify_failed(result["failed"])
            else:
                notify(ALREADY_ADDED_MESSAGE)
            return
        # 複数レイヤーの配布なら、残りが1件でも利用者に確認してから追加する。
        selected = (
            choose_layers(candidates) if len(result["layers"]) > 1 else candidates
        )
        # モーダル画面の表示中もイベントが処理されるため、状態を再確認する。
        if not selected or not _is_current(task, layer_id, url):
            return
        if mode == "kumoy":
            # 一時ディレクトリの寿命をアップロード処理へ渡す。
            upload_workspace, workspace = workspace, None
            kumoy_upload.upload_layers(
                [(provider, uri, name) for provider, path, name, uri in selected],
                upload_workspace,
                is_current=lambda: _is_current(task, layer_id, url),
            )
            if result["failed"]:
                _notify_failed(result["failed"])
            return
        project = QgsProject.instance()
        index_layer = project.mapLayer(layer_id)
        added, failed = [], list(result["failed"])
        # 同じ配布の二重起動は _pending が防ぐため、候補はモーダル後も未追加のままである。
        for provider, path, name, uri in selected:
            layer_class = QgsVectorLayer if provider == "ogr" else QgsRasterLayer
            layer = layer_class(uri, name, provider)
            if not layer.isValid():
                failed.append(name)
                continue
            encoding_check.apply_detected_encoding(layer)
            layer.setCustomProperty(RESOURCE_PROPERTY, url)
            added.append(layer)
        if not added:
            _show_mesh_error(target, f"レイヤーを読み込めません。\n{', '.join(failed)}")
            return
        project.addMapLayers(added)
        if utils.iface is not None:
            utils.iface.setActiveLayer(index_layer)
        if failed:
            notify(
                f"{len(added)}レイヤーを追加。読み込み失敗: {', '.join(failed)}",
                warning=True,
            )
        else:
            if mode == "save":
                # 選んだ分ではなく配布の全レイヤーを記録し、load_mesh が全件追加済みの判定に使う。
                index_layer.setCustomProperty(f"ksj/loaded/{url}", sources)
            notify(
                f"{len(added)}レイヤーを追加しました。続けて別のメッシュを選べます。"
            )
    finally:
        if workspace is not None:
            # 追加できたレイヤーに寿命を委ね、1 つもなければ（例外を含む）削除する。
            temporary_files.release_when_closed(workspace)


def load_mesh(layer_id, feature_id):
    layer = QgsProject.instance().mapLayer(layer_id)
    if not is_index_layer(layer):
        return
    feature = layer.getFeature(feature_id)
    if not feature.isValid():
        return
    code = feature["mesh_code"]
    target = f"メッシュ {code} のデータ"
    try:
        resources = json.loads(feature["resources"])
    except (TypeError, ValueError):
        resources = None
    if not isinstance(resources, list) or any(
        not isinstance(item, dict) or not item.get("url") or not item.get("filename")
        for item in resources
    ):
        _show_mesh_error(
            target, "配布情報を読み取れません。メッシュ索引を作り直してください。"
        )
        return
    if not resources:
        _show_mesh_error(
            target,
            "このメッシュに配布データがありません。別のメッシュを選んでください。",
        )
        return
    resource = choose_resource(resources, code)
    if resource is None:
        return
    url = resource["url"]
    member = resource.get("member")
    # 同じZIPの別区画も続けて選べるように、取得・追加状態はメンバー単位に分ける。
    key = f"{url}#{member}" if member else url
    if key in _pending:
        notify("この配布ファイルは読み込み中です。")
        return
    mode = local_storage.loading_mode()
    if mode == "kumoy" and not kumoy_upload.ready():
        return
    directory = local_storage.download_directory()
    workspace = (
        temporary_files.workspace()
        if local_storage.uses_temporary_workspace(mode)
        else None
    )
    if mode == "save":
        expected = layer.customProperty(f"ksj/loaded/{key}", [])
        if expected and set(expected).issubset(loaded_sources(key)):
            notify(ALREADY_ADDED_MESSAGE)
            return
        if not directory:
            directory = local_storage.choose_download_directory()
            if not directory:
                return
    survey.prompt_for_download(url, directory, member)
    name = Path(member).name if member else resource["filename"]
    task = QgsTask.fromFunction(
        f"KSJ: {name}",
        partial(scan_resource, member=member) if member else scan_resource,
        url,
        directory,
        workspace.name if workspace else None,
        on_finished=lambda exception, result=None: finish_loading(
            task,
            layer_id,
            key,
            exception,
            result,
            mode=mode,
            workspace=workspace,
            target=f"{target}（{name}）",
        ),
    )
    task.setDependentLayers([layer])
    _pending[key] = task
    QgsApplication.taskManager().addTask(task)
    notify(f"読み込み中: {name}")


def cancel_pending():
    """アンロード後のコールバックがレイヤーを追加しないようにする。"""
    tasks = list(_pending.values())
    _pending.clear()
    for task in tasks:
        task.cancel()
