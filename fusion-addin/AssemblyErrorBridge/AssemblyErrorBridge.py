# AssemblyErrorBridge — Fusion 360 add-in
# HTTP JSON bridge for a Node.js MCP server. Fusion API runs on the main thread via CustomEvent.

import adsk.core
import adsk.fusion
import traceback
import json
import threading
import uuid
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn

_app = None
_ui = None

BRIDGE_EVENT_ID = "AssemblyErrorBridgeEvent_v1"
_http_server = None
_http_thread = None
_custom_event = None
_custom_handler = None

# req_id -> (threading.Event, result dict with keys ok, data or error)
_pending = {}
_pending_lock = threading.Lock()


def _json_response(handler, status, obj):
    body = json.dumps(obj, indent=2).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


class BridgeCustomEventHandler(adsk.core.CustomEventHandler):
    def notify(self, args):
        req_id = None
        payload = None
        try:
            info = json.loads(args.additionalInfo)
            req_id = info.get("req_id")
            tool = info.get("tool")
            arguments = info.get("arguments") or {}
            result = _dispatch_tool(tool, arguments)
            payload = {"ok": True, "data": result}
        except Exception:
            payload = {"ok": False, "error": traceback.format_exc()}

        if not req_id:
            return

        with _pending_lock:
            slot = _pending.pop(req_id, None)
        if slot:
            ev, box = slot
            box["payload"] = payload
            ev.set()


def _get_design():
    app = adsk.core.Application.get()
    design = adsk.fusion.Design.cast(app.activeProduct)
    if not design:
        raise RuntimeError("No active Fusion design (open a design document).")
    return design


def _entity_label(obj):
    """Best-effort label for BRepBody / proxy / other Fusion entities."""
    if obj is None:
        return None
    try:
        nm = getattr(obj, "name", None)
        if nm:
            return nm
    except Exception:
        pass
    try:
        return str(obj.objectType)
    except Exception:
        return type(obj).__name__


def _joint_type_name(jt):
    """Map JointTypes enum value to a readable Fusion name."""
    try:
        jt_enum = adsk.fusion.JointTypes
        for name in dir(jt_enum):
            if name.startswith("_"):
                continue
            try:
                if getattr(jt_enum, name) == jt:
                    return name
            except Exception:
                continue
    except Exception:
        pass
    return str(jt)


def _collect_occurrence_bodies(occurrences, coll):
    for i in range(occurrences.count):
        occ = occurrences.item(i)
        comp = occ.component
        for j in range(comp.bRepBodies.count):
            body = comp.bRepBodies.item(j)
            try:
                coll.add(body)
            except Exception:
                pass
        _collect_occurrence_bodies(comp.occurrences, coll)


def _tool_find_interference(_args):
    design = _get_design()
    root = design.rootComponent
    bodies = adsk.core.ObjectCollection.create()
    for j in range(root.bRepBodies.count):
        bodies.add(root.bRepBodies.item(j))
    _collect_occurrence_bodies(root.occurrences, bodies)

    if bodies.count < 2:
        return {
            "message": "Need at least two bodies for interference analysis.",
            "bodyCount": bodies.count,
            "interferences": [],
        }

    inp = design.createInterferenceInput(bodies)
    inp.isSolidInterference = True
    results = design.analyzeInterference(inp)
    out = []
    for i in range(results.count):
        r = results.item(i)
        row = {"index": i}
        try:
            e1 = getattr(r, "entityOne", None)
            e2 = getattr(r, "entityTwo", None)
            row["entityOne"] = _entity_label(e1)
            row["entityTwo"] = _entity_label(e2)
        except Exception:
            row["entity_error"] = traceback.format_exc()
        ib = None
        try:
            ib = getattr(r, "interferenceBody", None)
            if ib is not None:
                row["interferenceBody"] = _entity_label(ib)
        except Exception:
            pass
        vol = None
        for attr in ("volume", "interferenceVolume"):
            try:
                v = getattr(r, attr, None)
                if v is not None:
                    vol = v
                    break
            except Exception:
                pass
        if vol is None and ib is not None:
            try:
                vol = getattr(ib, "volume", None)
            except Exception:
                pass
        row["volume"] = vol
        out.append(row)
    return {
        "interferenceCount": results.count,
        "interferences": out,
    }


def _occurrence_grounded(occ):
    try:
        return bool(occ.isGrounded)
    except Exception:
        return False


def _tool_validate_assembly(_args):
    design = _get_design()
    root = design.rootComponent
    issues = []
    grounded = []
    n_occ = root.occurrences.count
    for i in range(n_occ):
        occ = root.occurrences.item(i)
        if _occurrence_grounded(occ):
            grounded.append(occ.name)
    if n_occ == 0:
        issues.append(
            "No root-level component occurrences — insert parts into this assembly or make sure the correct design is active."
        )
    elif not grounded:
        issues.append(
            "No grounded occurrences found at root level — assembly may be under-constrained for simulation."
        )

    jc = root.joints.count if root.joints else 0
    rgc = 0
    try:
        rgc = root.rigidGroups.count if root.rigidGroups else 0
    except Exception:
        pass

    return {
        "rootOccurrenceCount": n_occ,
        "groundedOccurrences": grounded,
        "jointCount": jc,
        "rigidGroupCount": rgc,
        "issues": issues,
    }


def _tool_detect_missing_constraints(_args):
    design = _get_design()
    root = design.rootComponent
    loose = []
    for i in range(root.occurrences.count):
        occ = root.occurrences.item(i)
        if occ.isGrounded:
            continue
        name = occ.name
        found = False
        for j in range(root.joints.count):
            joint = root.joints.item(j)
            try:
                o1 = joint.occurrenceOne
                o2 = joint.occurrenceTwo
                tok = occ.entityToken
                if (o1 and o1.entityToken == tok) or (o2 and o2.entityToken == tok):
                    found = True
                    break
            except Exception:
                pass
        if not found:
            loose.append(
                {
                    "occurrence": name,
                    "note": "No root-level joint references this occurrence as occurrenceOne/Two (heuristic; nested assemblies not fully walked).",
                }
            )
    joint_refs = []
    for j in range(root.joints.count):
        joint = root.joints.item(j)
        try:
            o1 = joint.occurrenceOne
            o2 = joint.occurrenceTwo
            joint_refs.append(
                {
                    "joint": joint.name,
                    "occurrenceOne": o1.name if o1 else None,
                    "occurrenceTwo": o2.name if o2 else None,
                }
            )
        except Exception as ex:
            joint_refs.append({"joint": joint.name, "error": str(ex)})

    return {
        "possiblyUnderConstrainedOccurrences": loose,
        "rootJointOccurrenceRefs": joint_refs,
        "note": (
            "Heuristic only: uses Joint.occurrenceOne/Two at the assembly root. "
            "As-built joints, contacts, nested constraints, or geometry-only rigid "
            "mates may still fully constrain parts not listed here."
        ),
    }


def _tool_simulate_motion(_args):
    design = _get_design()
    root = design.rootComponent
    summary = []
    for i in range(root.joints.count):
        j = root.joints.item(i)
        try:
            jt = j.jointMotion.jointType
            try:
                raw = int(jt)
            except Exception:
                raw = None
            summary.append(
                {"name": j.name, "jointType": _joint_type_name(jt), "jointTypeRaw": raw}
            )
        except Exception:
            summary.append({"name": j.name, "jointType": "unknown"})
    return {
        "note": "This tool does not run a full motion solver; it lists joint types for reasoning.",
        "joints": summary,
    }


def _tool_analyze_joint_limits(_args):
    design = _get_design()
    root = design.rootComponent
    rows = []
    for i in range(root.joints.count):
        j = root.joints.item(i)
        row = {"name": j.name}
        try:
            jm = j.jointMotion
            row["type"] = _joint_type_name(jm.jointType)
            try:
                row["typeRaw"] = int(jm.jointType)
            except Exception:
                row["typeRaw"] = None
            if jm.jointType == adsk.fusion.JointTypes.RevoluteJointType:
                row["hasLimits"] = bool(jm.hasRotationLimits)
                if jm.hasRotationLimits:
                    row["rotationMinimum"] = jm.rotationLimits.minimumValue
                    row["rotationMaximum"] = jm.rotationLimits.maximumValue
        except Exception as e:
            row["error"] = str(e)
        rows.append(row)
    return {"joints": rows}


def _tool_repair_alignment(_args):
    return {
        "suggestions": [
            "Use Ground on the primary structural component.",
            "Apply As-Built Joint or standard Joint to align datums before rigid joint groups.",
            "Run Interference Detection and resolve overlaps before driving motion.",
        ],
        "note": "Automated repair is not performed from this bridge.",
    }


def _tool_check_manufacturing_risk(_args):
    return {
        "note": "CAM and tolerance validation require process-specific rules; this is a stub.",
        "flags": [
            "Export STEP for DFM tools if you need true manufacturing checks.",
        ],
    }


def _dispatch_tool(tool, arguments):
    if tool in ("check_collisions", "find_interference"):
        return _tool_find_interference(arguments)
    if tool == "validate_assembly":
        return _tool_validate_assembly(arguments)
    if tool == "detect_missing_constraints":
        return _tool_detect_missing_constraints(arguments)
    if tool == "simulate_motion":
        return _tool_simulate_motion(arguments)
    if tool == "analyze_joint_limits":
        return _tool_analyze_joint_limits(arguments)
    if tool == "repair_alignment":
        return _tool_repair_alignment(arguments)
    if tool == "check_manufacturing_risk":
        return _tool_check_manufacturing_risk(arguments)
    raise RuntimeError("Unknown tool: " + str(tool))


class ThreadingHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True


class BridgeHTTPHandler(BaseHTTPRequestHandler):
    server_version = "AssemblyErrorBridge/0.1"

    def log_message(self, fmt, *args):
        # Avoid spamming stderr inside Fusion.
        pass

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path in ("/", "/health"):
            _json_response(
                self,
                200,
                {
                    "status": "ok",
                    "service": "AssemblyErrorBridge",
                    "event": BRIDGE_EVENT_ID,
                },
            )
            return
        self.send_error(404)

    def do_POST(self):
        if self.path != "/mcp-tool":
            self.send_error(404)
            return
        length = int(self.headers.get("Content-Length", "0") or 0)
        raw = self.rfile.read(length).decode("utf-8") if length else "{}"
        try:
            body = json.loads(raw)
        except Exception:
            _json_response(self, 400, {"ok": False, "error": "Invalid JSON body"})
            return

        tool = body.get("tool")
        arguments = body.get("arguments") or {}
        if not tool:
            _json_response(self, 400, {"ok": False, "error": "Missing tool"})
            return

        app = adsk.core.Application.get()
        req_id = str(uuid.uuid4())
        ev = threading.Event()
        box = {}
        with _pending_lock:
            _pending[req_id] = (ev, box)

        payload = json.dumps(
            {"req_id": req_id, "tool": tool, "arguments": arguments}
        )
        app.fireCustomEvent(BRIDGE_EVENT_ID, payload)

        if not ev.wait(timeout=120):
            with _pending_lock:
                _pending.pop(req_id, None)
            _json_response(
                self,
                504,
                {"ok": False, "error": "Timeout waiting for Fusion main thread."},
            )
            return

        result = box.get("payload", {"ok": False, "error": "No result"})
        status = 200 if result.get("ok") else 500
        _json_response(self, status, result)

def start_server(app, port=8767):
    global _http_server, _http_thread
    if _http_server:
        return

    def serve():
        global _http_server
        try:
            _http_server = ThreadingHTTPServer(("127.0.0.1", port), BridgeHTTPHandler)
            app.log(f"AssemblyErrorBridge listening on http://127.0.0.1:{port}")
            _http_server.serve_forever()
        except Exception:
            app.log("AssemblyErrorBridge HTTP server failed:\n" + traceback.format_exc())

    _http_thread = threading.Thread(target=serve, daemon=True)
    _http_thread.start()


def stop_server():
    global _http_server, _http_thread
    if _http_server:
        try:
            _http_server.shutdown()
        except Exception:
            pass
        _http_server = None
    _http_thread = None


def run(context):
    global _app, _ui, _custom_event, _custom_handler
    try:
        _app = adsk.core.Application.get()
        _ui = _app.userInterface

        try:
            _app.unregisterCustomEvent(BRIDGE_EVENT_ID)
        except Exception:
            pass

        _custom_handler = BridgeCustomEventHandler()
        _custom_event = _app.registerCustomEvent(BRIDGE_EVENT_ID)
        _custom_event.add(_custom_handler)

        port = 8767
        start_server(_app, port)
        _app.log(
            f"AssemblyErrorBridge: HTTP bridge at http://127.0.0.1:{port}/health "
            "(set FUSION_BRIDGE_URL for the Node MCP server)."
        )
    except Exception:
        if _ui:
            _ui.messageBox("AssemblyErrorBridge failed:\n" + traceback.format_exc())


def stop(context):
    global _custom_event, _custom_handler
    try:
        stop_server()
        if _custom_event and _custom_handler:
            _custom_event.remove(_custom_handler)
        adsk.core.Application.get().unregisterCustomEvent(BRIDGE_EVENT_ID)
    except Exception:
        pass
