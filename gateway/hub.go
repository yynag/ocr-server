package main

import (
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"log/slog"
	"sync"
	"time"

	"github.com/gorilla/websocket"
)

const (
	wsReadLimit    = 20 << 20 // 节点回包上限，需大于 HTTP 请求体
	wsPingInterval = 5 * time.Second
	wsPongWait     = 30 * time.Second // 读空闲上限；Pong 与已读到的业务帧都会续期
	wsWriteWait    = 10 * time.Second // 仅用于 Ping 控制帧
	wsOCRWriteWait = 60 * time.Second // 仅用于 OCR 下发 WriteMessage
)

// jobResult 是一次识别在网关侧的落点，Status 直接映射为 HTTP 状态码。
type jobResult struct {
	OK      bool   `json:"ok"`
	Status  int    `json:"status"`
	Text    string `json:"text"`
	Message string `json:"message"`
}

// wsInbound 对应节点经 WebSocket 回传的 JSON。
type wsInbound struct {
	ID      string `json:"id"`
	Type    string `json:"type"`
	OK      bool   `json:"ok"`
	Status  int    `json:"status"`
	Text    string `json:"text"`
	Message string `json:"message"`
}

// workerConn 是一条 OCR 节点长连接。
// pending 挂在连接自己身上，一条断开才不会把其他节点上的请求一起失败掉。
// gorilla/websocket 并发写不安全，发送必须持有 sendMu，且不能和 Hub 的大锁叠在一起。
type workerConn struct {
	conn        *websocket.Conn
	sendMu      sync.Mutex
	remote      string
	connectedAt time.Time
	pending     map[string]*pendingReq
}

// pendingReq 是一次已登记、尚未回包的请求。
type pendingReq struct {
	ch chan jobResult
}

// Hub 维护在线节点列表。切片顺序就是轮换顺序。
type Hub struct {
	mu      sync.Mutex
	workers []*workerConn
	stats   *Stats
	timeout time.Duration
}

func newHub(timeout time.Duration, stats *Stats) *Hub {
	return &Hub{
		stats:   stats,
		timeout: timeout,
	}
}

func (h *Hub) workerConnected() bool {
	h.mu.Lock()
	defer h.mu.Unlock()
	return len(h.workers) > 0
}

// attach 把新连接追加到列表，不关闭已经在线的节点。
// 退出时只按指针移除自己：对端重连会新建一条 workerConn，不能把后来者删掉。
func (h *Hub) attach(conn *websocket.Conn, remote string) {
	incoming := &workerConn{
		conn:        conn,
		remote:      remote,
		connectedAt: time.Now(),
		pending:     make(map[string]*pendingReq),
	}

	h.mu.Lock()
	h.workers = append(h.workers, incoming)
	h.stats.onWorkerConnect(remote, incoming.connectedAt)
	h.mu.Unlock()
	slog.Info("OCR 节点已接入", "remote", remote)

	defer func() {
		h.mu.Lock()
		// 写入失败可能已经按指针摘掉这台。pending 仍挂在连接上。
		h.removeWorkerLocked(incoming)
		doomed := takePendingLocked(incoming)
		h.stats.onWorkerDisconnect(remote, incoming.connectedAt)
		h.mu.Unlock()
		h.deliver(doomed, jobResult{OK: false, Status: 500, Text: "服务端错误"})
		slog.Info("OCR 节点已断开", "remote", remote)
		_ = conn.Close()
	}()

	conn.SetReadLimit(wsReadLimit)
	_ = conn.SetReadDeadline(time.Now().Add(wsPongWait))
	conn.SetPongHandler(func(string) error {
		return conn.SetReadDeadline(time.Now().Add(wsPongWait))
	})

	done := make(chan struct{})
	defer close(done)
	go pingLoop(incoming, done)

	for {
		_, data, err := conn.ReadMessage()
		if err != nil {
			return
		}
		// 解析失败也续期：帧已经读到，不能再按空闲读超时断开。
		_ = conn.SetReadDeadline(time.Now().Add(wsPongWait))
		var msg wsInbound
		if err := json.Unmarshal(data, &msg); err != nil {
			slog.Warn("忽略无法解析的节点回包", "err", err, "remote", remote)
			continue
		}
		if msg.ID == "" {
			continue
		}
		h.mu.Lock()
		var ch chan jobResult
		if incoming.pending != nil {
			if req := incoming.pending[msg.ID]; req != nil {
				delete(incoming.pending, msg.ID)
				ch = req.ch
			}
		}
		h.mu.Unlock()
		if ch == nil {
			// 超时后节点才回包，这次等待已经结束。
			continue
		}
		if msg.Status == 0 {
			if msg.OK {
				msg.Status = 200
			} else {
				msg.Status = 500
			}
		}
		select {
		case ch <- jobResult{OK: msg.OK, Status: msg.Status, Text: msg.Text, Message: msg.Message}:
		default:
		}
	}
}

// submit 取列表第一台并放到队尾。写入成功后只等这一台回包，识别失败不改试。
// 写入失败则按指针删掉、关闭这条连接，立刻返回 500。由客户端重试。
// 一开始没有节点返回 503。写入失败发生在 beginRequest 之前，只记一次拒绝。
func (h *Hub) submit(payload string) jobResult {
	id := newID()
	req, err := json.Marshal(map[string]string{
		"id":      id,
		"type":    "ocr",
		"payload": payload,
	})
	if err != nil {
		h.stats.rejectRequest()
		return jobResult{OK: false, Status: 500, Text: "请求编码失败"}
	}

	w := h.takeHead()
	if w == nil {
		h.stats.rejectRequest()
		return jobResult{OK: false, Status: 503, Text: "OCR 节点未连接"}
	}
	res, done := h.writeAndWait(w, id, req)
	if done {
		return res
	}
	h.mu.Lock()
	h.removeWorkerLocked(w)
	h.mu.Unlock()
	_ = w.conn.Close()
	h.stats.rejectRequest()
	return jobResult{OK: false, Status: 500, Text: "服务端错误"}
}

// takeHead 在锁里取第一台，并把它放到队尾。没有节点时返回 nil。
func (h *Hub) takeHead() *workerConn {
	h.mu.Lock()
	defer h.mu.Unlock()
	if len(h.workers) == 0 {
		return nil
	}
	w := h.workers[0]
	h.workers = append(h.workers[1:], w)
	return w
}

// writeAndWait 向一台节点写入并等待。
// 返回 false 表示没写进去：调用方按指针摘掉并关闭，此时还不能 beginRequest。
// 写套接字时不持有 Hub 锁，避免和读循环的清理互相卡住。
func (h *Hub) writeAndWait(w *workerConn, id string, req []byte) (jobResult, bool) {
	ticket := &pendingReq{ch: make(chan jobResult, 1)}

	h.mu.Lock()
	if !h.containsLocked(w) || w.pending == nil {
		h.mu.Unlock()
		return jobResult{}, false
	}
	w.pending[id] = ticket
	h.mu.Unlock()

	w.sendMu.Lock()
	_ = w.conn.SetWriteDeadline(time.Now().Add(wsOCRWriteWait))
	writeErr := w.conn.WriteMessage(websocket.TextMessage, req)
	w.sendMu.Unlock()
	if writeErr != nil {
		// 先从 pending 摘掉，避免断开清理把这次尚未发出的请求再收成 500。
		h.mu.Lock()
		if w.pending != nil {
			delete(w.pending, id)
		}
		h.mu.Unlock()
		slog.Error("向 OCR 节点写入失败", "err", writeErr, "remote", w.remote)
		return jobResult{}, false
	}

	h.stats.beginRequest()
	started := time.Now()
	select {
	case res := <-ticket.ch:
		h.stats.endRequest(res.OK && res.Status >= 200 && res.Status < 300, time.Since(started))
		if res.Status <= 0 {
			res.Status = 500
		}
		return res, true
	case <-time.After(h.timeout):
		h.dropPending(w, id)
		h.stats.endRequest(false, time.Since(started))
		return jobResult{OK: false, Status: 504, Text: "OCR识别超时"}, true
	}
}

func (h *Hub) dropPending(w *workerConn, id string) {
	h.mu.Lock()
	if w.pending != nil {
		delete(w.pending, id)
	}
	h.mu.Unlock()
}

func (h *Hub) containsLocked(target *workerConn) bool {
	for _, cur := range h.workers {
		if cur == target {
			return true
		}
	}
	return false
}

// removeWorkerLocked 只删除仍然是这条连接的表项。
func (h *Hub) removeWorkerLocked(target *workerConn) bool {
	for i, cur := range h.workers {
		if cur != target {
			continue
		}
		h.workers = append(h.workers[:i], h.workers[i+1:]...)
		return true
	}
	return false
}

func takePendingLocked(w *workerConn) []*pendingReq {
	if w.pending == nil {
		return nil
	}
	out := make([]*pendingReq, 0, len(w.pending))
	for _, req := range w.pending {
		out = append(out, req)
	}
	w.pending = nil
	return out
}

// deliver 把断开结果交给这条连接上还在等的请求。
func (h *Hub) deliver(reqs []*pendingReq, res jobResult) {
	for _, req := range reqs {
		if req == nil {
			continue
		}
		select {
		case req.ch <- res:
		default:
		}
	}
}

// pingLoop 定期发 Ping；对端超时未 Pong 时由读超时把 attach 循环打断。
func pingLoop(w *workerConn, done <-chan struct{}) {
	ticker := time.NewTicker(wsPingInterval)
	defer ticker.Stop()
	for {
		select {
		case <-done:
			return
		case <-ticker.C:
			w.sendMu.Lock()
			err := w.conn.WriteControl(websocket.PingMessage, nil, time.Now().Add(wsWriteWait))
			w.sendMu.Unlock()
			if err != nil {
				_ = w.conn.Close()
				return
			}
		}
	}
}

func newID() string {
	var b [16]byte
	if _, err := rand.Read(b[:]); err != nil {
		return hex.EncodeToString([]byte(time.Now().Format(time.RFC3339Nano)))
	}
	return hex.EncodeToString(b[:])
}
