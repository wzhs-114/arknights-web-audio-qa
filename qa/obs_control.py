"""Local OBS WebSocket v5 control. Never change the user's OBS settings."""
import base64
import hashlib
import json
import os
import socket
import time
from contextlib import contextmanager
from pathlib import Path


class ObsError(RuntimeError):
    pass


def _digest(value):
    return base64.b64encode(hashlib.sha256(value.encode("utf-8")).digest()).decode("ascii")


def _receive(ws, deadline):
    packet = json.loads(ws.recv(timeout=max(0.001, deadline - time.monotonic())))
    return packet["op"], packet["d"]


def identify(ws, password):
    deadline = time.monotonic() + 4
    op, hello = _receive(ws, deadline)
    if op != 0 or hello.get("rpcVersion", 0) < 1 or not hello.get("authentication"):
        raise ObsError("需要开启认证的 OBS WebSocket 5.x 服务")
    auth = hello["authentication"]
    signature = _digest(_digest(password + auth["salt"]) + auth["challenge"])
    # Outputs and Scenes. Track manual stop/restart, pause, file split and scene switches.
    ws.send(json.dumps({"op": 1, "d": {"rpcVersion": 1, "authentication": signature,
                                      "eventSubscriptions": (1 << 6) | (1 << 2)}}))
    op, result = _receive(ws, deadline)
    if op != 2 or result.get("negotiatedRpcVersion") != 1:
        raise ObsError("OBS 未确认连接，请检查认证配置")


@contextmanager
def local_obs():
    config = Path(os.environ["APPDATA"]) / "obs-studio/plugin_config/obs-websocket/config.json"
    settings = json.loads(config.read_text(encoding="utf-8-sig"))
    if settings.get("server_enabled") is not True:
        raise ObsError("OBS WebSocket 服务未启用。到 OBS 的工具菜单启用服务器，保留身份验证并点确定。")
    if not settings.get("auth_required") or not settings.get("server_password"):
        raise ObsError("请在 OBS 中开启身份验证并设置密码，无需把密码发出来")
    try:
        from websockets.sync.client import connect
        from websockets.exceptions import WebSocketException
    except ImportError as exc:
        raise ObsError("缺少 websockets，请检查 requirements-obs.txt") from exc
    port = int(settings["server_port"])
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=3) as sock:
            sock.settimeout(None)
            with connect(f"ws://127.0.0.1:{port}", sock=sock, proxy=None,
                         open_timeout=4, close_timeout=1, compression=None) as ws:
                identify(ws, settings["server_password"])
                yield OBS(ws)
    except (WebSocketException, ConnectionError, TimeoutError) as exc:
        raise ObsError("本机 OBS 连接失败或中断，请核对服务、认证和 OBS 当前录制状态") from exc


class OBS:
    def __init__(self, ws):
        self.ws = ws
        self.serial = 0
        self.owned = False
        self.start_requested = False
        self.starts = 0
        self.lost = False
        self.changed = False
        self.last_ms = 0

    def _event(self, event):
        if not self.start_requested:
            return
        kind = event.get("eventType")
        if kind in ("CurrentProgramSceneChanged", "RecordFileChanged"):
            self.changed = True
        if kind != "RecordStateChanged":
            return
        state = event["eventData"]["outputState"]
        if state == "OBS_WEBSOCKET_OUTPUT_STARTED":
            self.starts += 1
            if self.starts > 1:
                self.lost = True
        elif state in ("OBS_WEBSOCKET_OUTPUT_STOPPING", "OBS_WEBSOCKET_OUTPUT_STOPPED"):
            self.lost = True
        elif state in ("OBS_WEBSOCKET_OUTPUT_PAUSED", "OBS_WEBSOCKET_OUTPUT_RESUMED"):
            self.changed = True

    def call(self, name, timeout=4):
        self.serial += 1
        request = {"requestType": name, "requestId": str(self.serial)}
        self.ws.send(json.dumps({"op": 6, "d": request}))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            op, msg = _receive(self.ws, deadline)
            if op == 5:
                self._event(msg)
                continue
            if op != 7 or msg.get("requestId") != request["requestId"] or msg.get("requestType") != name:
                raise ObsError(f"OBS 回执不匹配，停止联动 ({name})")
            status = msg["requestStatus"]
            if not status.get("result"):
                raise ObsError(f"OBS 拒绝 {name}，状态码 {status.get('code')}")
            return msg.get("responseData", {})
        raise ObsError(f"OBS {name} 超时，请检查实际录制状态")

    def inspect(self):
        version = self.call("GetVersion")
        needed = {"GetRecordStatus", "StartRecord", "StopRecord"}
        if not needed.issubset(version.get("availableRequests", [])):
            raise ObsError("当前 OBS 接口缺少必需的录制命令")
        scene = self.call("GetCurrentProgramScene")["currentProgramSceneName"]
        if not scene:
            raise ObsError("未能确认当前 OBS 场景")
        if self.call("GetRecordStatus")["outputActive"]:
            raise ObsError("OBS 已在录制，保留原录制，不接管")
        return {"version": version["obsVersion"], "scene": scene}

    def start(self):
        if self.start_requested or self.call("GetRecordStatus")["outputActive"]:
            raise ObsError("OBS 已在录制或已请求启动，不重复启动")
        self.start_requested = True
        self.call("StartRecord", timeout=8)
        self.owned = True

    def sample(self, origin_ns):
        begin = time.perf_counter_ns()
        status = self.call("GetRecordStatus")
        end = time.perf_counter_ns()
        if not status["outputActive"] and not self.starts and not self.lost and self.last_ms == 0:
            return None  # StartRecord may be acknowledged before graphics output starts.
        self._verify(status)
        if self.changed or status["outputPaused"]:
            raise ObsError("录制暂停、场景切换或分卷，时间轴需复核")
        ms = status["outputDuration"]
        self.last_ms = ms
        return {"mid_us": ((begin + end) // 2 - origin_ns) // 1000,
                "obs_ms": ms, "rtt_us": (end - begin) // 1000}

    def _verify(self, status):
        if self.lost or not status["outputActive"] or status["outputDuration"] < self.last_ms:
            self.lost = True
            raise ObsError("原录制已停止或被替换，不会停止其他录制")

    def finish(self):
        if not self.owned or self.lost:
            raise ObsError("无法确认本次录制的归属，请看 OBS 状态")
        self._verify(self.call("GetRecordStatus"))
        self.owned = False
        reply = self.call("StopRecord", timeout=12)
        path = reply.get("outputPath")
        if not path:
            raise ObsError("OBS 没有返回录像路径，请核对输出目录")
        return path
