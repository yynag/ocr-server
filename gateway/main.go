// OCR 公网中转站：对外提供 HTTP API，对内承接 OCR 节点的 WebSocket 长连接。
//
// 客户端只访问本进程；Windows OCR 节点主动连入 /ws。
// Hub 可同时挂多条连接，POST /ocr 按列表顺序轮换转发并等待回包。
package main

import (
	"crypto/subtle"
	"encoding/json"
	"io"
	"log/slog"
	"net/http"
	"os"
	"strconv"
	"strings"
	"time"

	"github.com/gorilla/websocket"
)

const (
	defaultPort     = "8080"
	defaultTimeoutS = 30.0
	maxOCRBodyBytes = 16 << 20 // 单次识别请求体上限，约 16 MiB
)

// config 来自环境变量，进程启动时一次性读入。
type config struct {
	addr    string        // 形如 ":8080"
	token   string        // OCR_API_TOKEN，来自 Authorization 头或 ?token=
	timeout time.Duration // 等待节点回包的最长时间
}

// server 把 HTTP 入口、节点连接与内存统计绑在一起。
type server struct {
	cfg      config
	hub      *Hub
	stats    *Stats
	upgrader websocket.Upgrader
}

func main() {
	slog.SetDefault(slog.New(slog.NewTextHandler(os.Stderr, &slog.HandlerOptions{
		Level: slog.LevelInfo,
	})))
	cfg := loadConfig()
	stats := newStats()
	s := &server{
		cfg:   cfg,
		hub:   newHub(cfg.timeout, stats),
		stats: stats,
		upgrader: websocket.Upgrader{
			ReadBufferSize:  4096,
			WriteBufferSize: 4096,
			// 节点不是浏览器，无需按 Origin 拦截。
			CheckOrigin: func(*http.Request) bool { return true },
		},
	}

	mux := http.NewServeMux()
	mux.HandleFunc("GET /healthz", s.handleHealthz)
	mux.HandleFunc("POST /ocr", s.handleOCR)
	mux.HandleFunc("GET /stats", s.handleStats)
	mux.HandleFunc("GET /ws", s.handleWS)

	// 不用 ReadTimeout / WriteTimeout：WebSocket 是长连接，
	// 整段生命周期套用超时会把节点活连接掐断。
	httpServer := &http.Server{
		Addr:              cfg.addr,
		Handler:           mux,
		ReadHeaderTimeout: 10 * time.Second,
		IdleTimeout:       120 * time.Second,
	}

	slog.Info("OCR 网关已启动", "addr", cfg.addr, "timeout_s", cfg.timeout.Seconds())
	if err := httpServer.ListenAndServe(); err != nil && err != http.ErrServerClosed {
		slog.Error("HTTP 服务异常退出", "err", err)
		os.Exit(1)
	}
}

// loadConfig 读取 OCR_API_TOKEN，以及可选的 PORT / OCR_TIMEOUT_S。
func loadConfig() config {
	token := strings.TrimSpace(os.Getenv("OCR_API_TOKEN"))
	if token == "" {
		slog.Error("必须设置环境变量 OCR_API_TOKEN")
		os.Exit(1)
	}
	port := strings.TrimSpace(os.Getenv("PORT"))
	if port == "" {
		port = defaultPort
	}
	timeoutS := defaultTimeoutS
	if raw := strings.TrimSpace(os.Getenv("OCR_TIMEOUT_S")); raw != "" {
		v, err := strconv.ParseFloat(raw, 64)
		if err != nil || v <= 0 {
			slog.Error("环境变量 OCR_TIMEOUT_S 无效", "value", raw)
			os.Exit(1)
		}
		timeoutS = v
	}
	return config{
		addr:    ":" + port,
		token:   token,
		timeout: time.Duration(timeoutS * float64(time.Second)),
	}
}

// handleHealthz 不鉴权，供探活使用：有节点返回 ok，否则 503。
func (s *server) handleHealthz(w http.ResponseWriter, _ *http.Request) {
	if !s.hub.workerConnected() {
		writePlain(w, http.StatusServiceUnavailable, "no worker")
		return
	}
	writePlain(w, http.StatusOK, "ok")
}

// handleOCR 将 Base64 图片轮换转给一台在线 OCR 节点，响应正文与节点返回的文本一致。
func (s *server) handleOCR(w http.ResponseWriter, r *http.Request) {
	if !s.authorize(w, r) {
		return
	}
	body, err := io.ReadAll(io.LimitReader(r.Body, maxOCRBodyBytes+1))
	if err != nil {
		writePlain(w, http.StatusBadRequest, "读取请求体失败")
		return
	}
	if len(body) == 0 {
		writePlain(w, http.StatusBadRequest, "图片 Base64 数据缺失或无效")
		return
	}
	if len(body) > maxOCRBodyBytes {
		writePlain(w, http.StatusRequestEntityTooLarge, "请求体过大")
		return
	}

	started := time.Now()
	res := s.hub.submit(string(body))
	slog.Info("ocr",
		"status", res.Status,
		"latency", time.Since(started).Truncate(time.Millisecond).String(),
		"bytes", len(body),
	)
	writePlain(w, res.Status, res.Text)
}

// handleStats 输出进程内存中的运行快照，重启后清零。
func (s *server) handleStats(w http.ResponseWriter, r *http.Request) {
	if !s.authorize(w, r) {
		return
	}
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	if err := json.NewEncoder(w).Encode(s.stats.snapshot()); err != nil {
		slog.Error("写入 stats 失败", "err", err)
	}
}

// handleWS 将 HTTP 升级为 WebSocket，随后阻塞在 attach 直到节点断开。
func (s *server) handleWS(w http.ResponseWriter, r *http.Request) {
	conn, err := s.upgrader.Upgrade(w, r, nil)
	if err != nil {
		slog.Error("WebSocket 升级失败", "err", err)
		return
	}
	s.hub.attach(conn, r.RemoteAddr)
}

// authorize 校验 Token：优先读查询参数 token，否则读 Authorization 头的原始值（无 Bearer 前缀）。
func (s *server) authorize(w http.ResponseWriter, r *http.Request) bool {
	provided := strings.TrimSpace(r.URL.Query().Get("token"))
	if provided == "" {
		provided = strings.TrimSpace(r.Header.Get("Authorization"))
	}
	if provided == "" || subtle.ConstantTimeCompare([]byte(provided), []byte(s.cfg.token)) != 1 {
		writePlain(w, http.StatusUnauthorized, "unauthorized")
		return false
	}
	return true
}

func writePlain(w http.ResponseWriter, status int, body string) {
	w.Header().Set("Content-Type", "text/plain; charset=utf-8")
	w.WriteHeader(status)
	_, _ = w.Write([]byte(body))
}
