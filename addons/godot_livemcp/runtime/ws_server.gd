extends RefCounted

signal client_authenticated(client_name: String, viewer_url: Variant)
signal client_disconnected()

const BIND_HOST: String = "127.0.0.1"
const PROTOCOL_VERSION: int = 1
const OUTBOUND_BUFFER_SIZE: int = 16777216
const INBOUND_BUFFER_SIZE: int = 1048576
const MAX_QUEUED_PACKETS: int = 128
const BACKPRESSURE_THRESHOLD_BYTES: int = 524288
const AUTH_TIMEOUT_MS: int = 2000
const CLOSE_GRACE_MS: int = 500
const MAX_PENDING_PEERS: int = 16
const AUTH_MAX_FAILS: int = 5
const AUTH_COOLDOWN_BASE_MS: int = 2000
const AUTH_COOLDOWN_MAX_MS: int = 10000

const WS_CLOSE_AUTH_FAILED: int = 4001
const WS_CLOSE_REPLACED: int = 4002

const ERR_PARSE: int = -32700
const ERR_INVALID_REQUEST: int = -32600
const ERR_METHOD_NOT_FOUND: int = -32601
const ERR_INVALID_PARAMS: int = -32602
const ERR_AUTH_FAILED: int = -32001
const ERR_SESSION_BUSY: int = -32010
const ERR_PROTOCOL_VERSION: int = -32011

var _tcp_server: TCPServer = TCPServer.new()
var _port: int = -1
var _expected_token: String = ""
var _metadata_provider: Callable = Callable()
var _handlers: Dictionary = {}

var _pending_peers: Array[Dictionary] = []
var _closing_peers: Array[Dictionary] = []
var _active_peer: WebSocketPeer = null
var _active_client_name: String = ""
var _active_viewer_url: Variant = null
var _active_supports_binary_rpc: bool = false
var _auth_fail_count: int = 0
var _auth_cooldown_until_ms: int = 0


func start(preferred_port: int, expected_token: String, metadata_provider: Callable) -> int:
	stop()
	_expected_token = expected_token
	_metadata_provider = metadata_provider

	var target_port: int = preferred_port
	if target_port < 0 or target_port > 65535:
		target_port = 0

	var err: Error = _tcp_server.listen(target_port, BIND_HOST)
	if err != OK and target_port != 0:
		err = _tcp_server.listen(0, BIND_HOST)
	if err != OK:
		return -1

	_port = _tcp_server.get_local_port()
	return _port


func stop() -> void:
	if _active_peer != null:
		_active_peer.close(1000, "Server shutting down")
		_active_peer = null
		_active_client_name = ""
		_active_viewer_url = null
		_active_supports_binary_rpc = false

	for entry: Dictionary in _pending_peers:
		var peer: WebSocketPeer = entry["peer"] as WebSocketPeer
		if peer != null:
			peer.close(1000, "Server shutting down")
	_pending_peers.clear()

	for entry: Dictionary in _closing_peers:
		var peer: WebSocketPeer = entry["peer"] as WebSocketPeer
		if peer != null:
			peer.close(1000, "Server shutting down")
	_closing_peers.clear()

	if _tcp_server.is_listening():
		_tcp_server.stop()
	_port = -1
	_auth_fail_count = 0
	_auth_cooldown_until_ms = 0


func get_port() -> int:
	return _port


func is_listening() -> bool:
	return _tcp_server.is_listening()


func has_active_client() -> bool:
	return _active_peer != null and _active_peer.get_ready_state() == WebSocketPeer.STATE_OPEN


func client_supports_binary_rpc() -> bool:
	return has_active_client() and _active_supports_binary_rpc


func can_send_frame() -> bool:
	if not has_active_client():
		return false
	return _active_peer.get_current_outbound_buffered_amount() < BACKPRESSURE_THRESHOLD_BYTES


func register_handler(method: String, handler: Callable) -> void:
	_handlers[method] = handler


func unregister_handler(method: String) -> void:
	_handlers.erase(method)


func send_result(req_id: Variant, result: Variant) -> bool:
	if req_id == null or not has_active_client():
		return false
	return _send_json_to_peer(_active_peer, {
		"jsonrpc": "2.0",
		"id": req_id,
		"result": result,
	})


func send_error(req_id: Variant, code: int, message: String, data: Variant = null) -> bool:
	if req_id == null or not has_active_client():
		return false
	return _send_error_to_peer(_active_peer, req_id, code, message, data)


func send_notification(method: String, params: Dictionary = {}) -> bool:
	if not has_active_client():
		return false
	return _send_json_to_peer(_active_peer, {
		"jsonrpc": "2.0",
		"method": method,
		"params": params,
	})


func send_gav1_packet(bytes: PackedByteArray) -> bool:
	if not can_send_frame():
		return false
	var err: Error = _active_peer.send(bytes, WebSocketPeer.WRITE_MODE_BINARY)
	if err == OK:
		_active_peer.poll()
	return err == OK


func send_gav2_packet(bytes: PackedByteArray) -> bool:
	if not has_active_client():
		return false
	var err: Error = _active_peer.send(bytes, WebSocketPeer.WRITE_MODE_BINARY)
	if err == OK:
		_active_peer.poll()
	return err == OK


func poll() -> void:
	var now_ms: int = Time.get_ticks_msec()
	_accept_new_connections(now_ms)
	_poll_closing_peers(now_ms)
	_poll_active_peer()
	_poll_pending_peers(now_ms)


func _accept_new_connections(now_ms: int) -> void:
	if not _tcp_server.is_listening():
		return
	while _tcp_server.is_connection_available():
		var tcp_conn: StreamPeerTCP = _tcp_server.take_connection()
		if tcp_conn == null:
			continue
		if _pending_peers.size() >= MAX_PENDING_PEERS:
			tcp_conn.disconnect_from_host()
			continue

		var peer: WebSocketPeer = WebSocketPeer.new()
		peer.outbound_buffer_size = OUTBOUND_BUFFER_SIZE
		peer.inbound_buffer_size = INBOUND_BUFFER_SIZE
		peer.max_queued_packets = MAX_QUEUED_PACKETS
		var err: Error = peer.accept_stream(tcp_conn)
		if err != OK:
			tcp_conn.disconnect_from_host()
			continue

		_pending_peers.append({
			"peer": peer,
			"deadline_ms": now_ms + AUTH_TIMEOUT_MS,
		})


func _poll_closing_peers(now_ms: int) -> void:
	var idx: int = _closing_peers.size() - 1
	while idx >= 0:
		var entry: Dictionary = _closing_peers[idx]
		var peer: WebSocketPeer = entry["peer"] as WebSocketPeer
		var deadline_ms: int = int(entry["close_deadline_ms"])
		if peer == null:
			_closing_peers.remove_at(idx)
			idx -= 1
			continue

		peer.poll()
		var state: WebSocketPeer.State = peer.get_ready_state()
		if state == WebSocketPeer.STATE_CLOSED or now_ms >= deadline_ms:
			_closing_peers.remove_at(idx)
		idx -= 1


func _poll_pending_peers(now_ms: int) -> void:
	var idx: int = _pending_peers.size() - 1
	while idx >= 0:
		var entry: Dictionary = _pending_peers[idx]
		var peer: WebSocketPeer = entry["peer"] as WebSocketPeer
		var deadline_ms: int = int(entry["deadline_ms"])
		if peer == null:
			_pending_peers.remove_at(idx)
			idx -= 1
			continue

		peer.poll()
		var state: WebSocketPeer.State = peer.get_ready_state()
		if state == WebSocketPeer.STATE_CLOSED:
			_pending_peers.remove_at(idx)
			idx -= 1
			continue

		if state == WebSocketPeer.STATE_OPEN and peer.get_available_packet_count() > 0:
			var handled: bool = _handle_pending_auth_packet(peer, now_ms)
			if handled:
				_pending_peers.remove_at(idx)
				idx -= 1
				continue

		if now_ms >= deadline_ms:
			_pending_peers.remove_at(idx)
			_close_and_track(peer, WS_CLOSE_AUTH_FAILED, "Auth timeout", now_ms)

		idx -= 1


func _handle_pending_auth_packet(peer: WebSocketPeer, now_ms: int) -> bool:
	var raw_bytes: PackedByteArray = peer.get_packet()
	if not peer.was_string_packet():
		_send_error_to_peer(peer, null, ERR_AUTH_FAILED, "AUTH_REQUIRED: First message must be JSON-RPC auth", {"code": "AUTH_REQUIRED"})
		_close_and_track(peer, WS_CLOSE_AUTH_FAILED, "Auth required", now_ms)
		return true

	var raw_text: String = raw_bytes.get_string_from_utf8()
	var parsed: Variant = _parse_jsonrpc_request(raw_text)
	if parsed == null:
		_send_error_to_peer(peer, null, ERR_PARSE, "AUTH_REQUIRED: Invalid JSON-RPC message", {"code": "AUTH_REQUIRED"})
		_close_and_track(peer, WS_CLOSE_AUTH_FAILED, "Invalid auth message", now_ms)
		return true

	var msg: Dictionary = parsed as Dictionary
	var req_id: Variant = _normalize_id(msg.get("id", null))
	var method: String = str(msg.get("method", ""))
	if method != "auth":
		_send_error_to_peer(peer, req_id, ERR_AUTH_FAILED, "AUTH_REQUIRED: First command must be auth", {"code": "AUTH_REQUIRED"})
		_close_and_track(peer, WS_CLOSE_AUTH_FAILED, "Auth required", now_ms)
		return true

	var raw_params: Variant = msg.get("params", {})
	if not (raw_params is Dictionary):
		_send_error_to_peer(peer, req_id, ERR_INVALID_PARAMS, "AUTH_FAILED: params must be an object", {"code": "AUTH_FAILED"})
		_close_and_track(peer, WS_CLOSE_AUTH_FAILED, "Invalid auth params", now_ms)
		return true

	if now_ms < _auth_cooldown_until_ms:
		var retry_ms: int = maxi(1, _auth_cooldown_until_ms - now_ms)
		_send_error_to_peer(
			peer,
			req_id,
			ERR_AUTH_FAILED,
			"AUTH_RATE_LIMITED: Too many failed authentication attempts",
			{"code": "AUTH_RATE_LIMITED", "retry_after_ms": retry_ms}
		)
		_close_and_track(peer, WS_CLOSE_AUTH_FAILED, "Auth rate limited", now_ms)
		return true

	var params: Dictionary = raw_params as Dictionary
	var token_val: Variant = params.get("token", null)
	if not (token_val is String) or not _tokens_equal(token_val as String, _expected_token):
		_auth_fail_count += 1
		if _auth_fail_count >= AUTH_MAX_FAILS:
			var shift: int = mini(3, _auth_fail_count - AUTH_MAX_FAILS)
			var cooldown_ms: int = mini(AUTH_COOLDOWN_MAX_MS, AUTH_COOLDOWN_BASE_MS * (1 << shift))
			_auth_cooldown_until_ms = now_ms + cooldown_ms
		_send_error_to_peer(peer, req_id, ERR_AUTH_FAILED, "AUTH_FAILED: Invalid session token", {"code": "AUTH_FAILED"})
		_close_and_track(peer, WS_CLOSE_AUTH_FAILED, "Invalid token", now_ms)
		return true

	_auth_fail_count = 0
	_auth_cooldown_until_ms = 0

	var proto_val: Variant = params.get("protocol_version", PROTOCOL_VERSION)
	if not _is_exact_int_value(proto_val) or int(proto_val) != PROTOCOL_VERSION:
		_send_error_to_peer(peer, req_id, ERR_PROTOCOL_VERSION, "PROTOCOL_VERSION_MISMATCH: Expected protocol_version 1", {"code": "PROTOCOL_VERSION_MISMATCH"})
		_close_and_track(peer, WS_CLOSE_AUTH_FAILED, "Protocol version mismatch", now_ms)
		return true

	var force_takeover: bool = false
	var takeover_val: Variant = params.get("force_takeover", false)
	if takeover_val is bool:
		force_takeover = takeover_val as bool

	if _active_peer != null and _active_peer.get_ready_state() != WebSocketPeer.STATE_CLOSED:
		if not force_takeover:
			_send_error_to_peer(
				peer,
				req_id,
				ERR_SESSION_BUSY,
				"SESSION_BUSY: Another client is already connected",
				{"code": "SESSION_BUSY", "connected_client_name": _active_client_name}
			)
			_close_and_track(peer, WS_CLOSE_AUTH_FAILED, "Session busy", now_ms)
			return true
		var old_peer: WebSocketPeer = _active_peer
		_active_peer = null
		_active_client_name = ""
		_active_viewer_url = null
		_active_supports_binary_rpc = false
		_close_and_track(old_peer, WS_CLOSE_REPLACED, "Session taken over", now_ms)
		client_disconnected.emit()
	elif _active_peer != null:
		_active_peer = null
		_active_client_name = ""
		_active_viewer_url = null
		_active_supports_binary_rpc = false
		client_disconnected.emit()

	var client_name_val: Variant = params.get("client_name", "unknown")
	var client_name: String = "unknown"
	if client_name_val is String and not (client_name_val as String).strip_edges().is_empty():
		client_name = (client_name_val as String).strip_edges()

	var viewer_url: Variant = null
	var viewer_url_val: Variant = params.get("viewer_url", null)
	if viewer_url_val is String and not (viewer_url_val as String).strip_edges().is_empty():
		viewer_url = (viewer_url_val as String).strip_edges()

	var supports_bin_val: Variant = params.get("supports_binary_rpc_frames", false)
	var supports_bin: bool = (supports_bin_val is bool) and (supports_bin_val as bool)

	_active_peer = peer
	_active_client_name = client_name
	_active_viewer_url = viewer_url
	_active_supports_binary_rpc = supports_bin

	var result: Dictionary = {"authenticated": true}
	if _metadata_provider.is_valid():
		var meta_val: Variant = _metadata_provider.call()
		if meta_val is Dictionary:
			result = meta_val as Dictionary
			result["authenticated"] = true

	_send_json_to_peer(peer, {
		"jsonrpc": "2.0",
		"id": req_id,
		"result": result,
	})
	client_authenticated.emit(_active_client_name, _active_viewer_url)
	return true


func _poll_active_peer() -> void:
	if _active_peer == null:
		return

	_active_peer.poll()
	var state: WebSocketPeer.State = _active_peer.get_ready_state()
	if state == WebSocketPeer.STATE_CLOSED:
		_active_peer = null
		_active_client_name = ""
		_active_viewer_url = null
		_active_supports_binary_rpc = false
		client_disconnected.emit()
		return

	if state != WebSocketPeer.STATE_OPEN:
		return

	while _active_peer != null and _active_peer.get_ready_state() == WebSocketPeer.STATE_OPEN and _active_peer.get_available_packet_count() > 0:
		var raw_bytes: PackedByteArray = _active_peer.get_packet()
		if not _active_peer.was_string_packet():
			continue

		var raw_text: String = raw_bytes.get_string_from_utf8()
		var parsed: Variant = _parse_jsonrpc_request(raw_text)
		if parsed == null:
			_send_error_to_peer(_active_peer, null, ERR_PARSE, "Invalid JSON-RPC request")
			continue

		var msg: Dictionary = parsed as Dictionary
		var req_id: Variant = _normalize_id(msg.get("id", null))
		var method: String = str(msg.get("method", ""))
		if method == "auth":
			_send_error_to_peer(_active_peer, req_id, ERR_INVALID_REQUEST, "Already authenticated")
			continue

		var raw_params: Variant = msg.get("params", {})
		if not (raw_params is Dictionary):
			_send_error_to_peer(_active_peer, req_id, ERR_INVALID_PARAMS, "params must be an object")
			continue

		if not _handlers.has(method):
			_send_error_to_peer(_active_peer, req_id, ERR_METHOD_NOT_FOUND, "Method not found: %s" % method)
			continue

		var handler: Callable = _handlers[method] as Callable
		if handler.is_valid():
			handler.call(req_id, raw_params as Dictionary)


func _close_and_track(peer: WebSocketPeer, code: int, reason: String, now_ms: int) -> void:
	peer.close(code, reason)
	peer.poll()
	if peer.get_ready_state() != WebSocketPeer.STATE_CLOSED:
		_closing_peers.append({
			"peer": peer,
			"close_deadline_ms": now_ms + CLOSE_GRACE_MS,
		})


func _parse_jsonrpc_request(raw_text: String) -> Variant:
	if raw_text.is_empty():
		return null
	var json: JSON = JSON.new()
	if json.parse(raw_text) != OK:
		return null
	var data: Variant = json.data
	if not (data is Dictionary):
		return null
	var dict: Dictionary = data as Dictionary
	if str(dict.get("jsonrpc", "")) != "2.0":
		return null
	var method_val: Variant = dict.get("method", null)
	if not (method_val is String) or (method_val as String).is_empty():
		return null
	return dict


func _send_error_to_peer(
	peer: WebSocketPeer,
	req_id: Variant,
	code: int,
	message: String,
	data: Variant = null
) -> bool:
	var err_obj: Dictionary = {
		"code": code,
		"message": message,
	}
	if data != null:
		err_obj["data"] = data
	return _send_json_to_peer(peer, {
		"jsonrpc": "2.0",
		"id": req_id,
		"error": err_obj,
	})


func _send_json_to_peer(peer: WebSocketPeer, payload: Dictionary) -> bool:
	if peer == null:
		return false
	var state: WebSocketPeer.State = peer.get_ready_state()
	if state != WebSocketPeer.STATE_OPEN:
		return false
	var err: Error = peer.send_text(JSON.stringify(payload))
	if err == OK:
		peer.poll()
	return err == OK


static func _normalize_id(raw_id: Variant) -> Variant:
	if raw_id is float:
		var f: float = raw_id as float
		if is_finite(f) and floor(f) == f:
			return int(f)
	return raw_id


static func _is_exact_int_value(value: Variant) -> bool:
	if value is int:
		return true
	if value is float:
		var f: float = value as float
		return is_finite(f) and floor(f) == f
	return false


static func _tokens_equal(a: String, b: String) -> bool:
	if a.is_empty() or b.is_empty():
		return false
	var bytes_a: PackedByteArray = a.to_utf8_buffer()
	var bytes_b: PackedByteArray = b.to_utf8_buffer()
	if bytes_a.size() != bytes_b.size():
		return false
	var diff: int = 0
	for i: int in range(bytes_a.size()):
		diff |= bytes_a[i] ^ bytes_b[i]
	return diff == 0
