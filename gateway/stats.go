package main

import (
	"sync"
	"time"
)

// statsNode 是一台当前在线的 OCR 节点。地址用对端 RemoteAddr（IP:端口）。
type statsNode struct {
	Addr        string `json:"地址"`
	ConnectedAt string `json:"接入时间"` // UTC RFC3339
}

// statsSnapshot 是 GET /stats 的对外 JSON。无人依赖旧英文字段，键直接用中文。
type statsSnapshot struct {
	StartedAt string      `json:"启动时间"` // 网关进程启动时间（UTC RFC3339）
	UptimeS   int64       `json:"运行秒数"`
	Nodes     []statsNode `json:"节点"`
	Requests  struct {
		Total    int64 `json:"总数"`  // 已受理请求数（含失败与进行中）
		Success  int64 `json:"成功"`  // 识别成功（HTTP 2xx）次数
		Fail     int64 `json:"失败"`  // 失败次数（无节点、超时、非 2xx 等）
		InFlight int64 `json:"进行中"` // 已发给节点、尚未返回的请求数
	} `json:"请求"`
	LatencyMS struct {
		Last float64 `json:"最近"` // 最近一次已完成请求的耗时（毫秒）
		Avg  float64 `json:"平均"` // 已完成请求的平均耗时（毫秒）；尚无完成时为 0
	} `json:"耗时毫秒"`
}

type workerStat struct {
	remote string
	at     time.Time
}

// Stats 只存在进程内存中，重启即清零。所有计数变更都经 mu 串行化。
type Stats struct {
	mu            sync.Mutex
	startedAt     time.Time
	workers       []workerStat
	total         int64
	success       int64
	fail          int64
	inFlight      int64
	lastLatencyMS float64
	sumLatencyMS  float64 // 累计耗时，用于计算平均，不对外暴露
	latencyCount  int64   // 已计入平均耗时的完成次数
}

func newStats() *Stats {
	return &Stats{startedAt: time.Now()}
}

func (s *Stats) onWorkerConnect(remote string, at time.Time) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.workers = append(s.workers, workerStat{remote: remote, at: at})
}

func (s *Stats) onWorkerDisconnect(remote string, at time.Time) {
	s.mu.Lock()
	defer s.mu.Unlock()
	for i, w := range s.workers {
		if w.remote == remote && w.at.Equal(at) {
			s.workers = append(s.workers[:i], s.workers[i+1:]...)
			return
		}
	}
}

// beginRequest 在请求已发给节点后调用：total 与 in_flight 同时加一。
func (s *Stats) beginRequest() {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.total++
	s.inFlight++
}

// rejectRequest 用于还没发给节点的请求（没有节点，或写入失败）：计入 total/fail，不进入 in_flight。
func (s *Stats) rejectRequest() {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.total++
	s.fail++
}

// endRequest 对应一次已发出请求的完成（成功、失败或超时）。
func (s *Stats) endRequest(success bool, latency time.Duration) {
	ms := float64(latency) / float64(time.Millisecond)
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.inFlight > 0 {
		s.inFlight--
	}
	if success {
		s.success++
	} else {
		s.fail++
	}
	s.lastLatencyMS = round1(ms)
	s.sumLatencyMS += ms
	s.latencyCount++
}

func (s *Stats) snapshot() statsSnapshot {
	now := time.Now()
	s.mu.Lock()
	defer s.mu.Unlock()

	var view statsSnapshot
	view.StartedAt = s.startedAt.UTC().Format(time.RFC3339)
	view.UptimeS = int64(now.Sub(s.startedAt).Seconds())
	// nil 切片会编码成 null；没有节点时也要给出空数组。
	view.Nodes = make([]statsNode, 0, len(s.workers))
	for _, w := range s.workers {
		view.Nodes = append(view.Nodes, statsNode{
			Addr:        w.remote,
			ConnectedAt: w.at.UTC().Format(time.RFC3339),
		})
	}
	view.Requests.Total = s.total
	view.Requests.Success = s.success
	view.Requests.Fail = s.fail
	view.Requests.InFlight = s.inFlight
	view.LatencyMS.Last = s.lastLatencyMS
	if s.latencyCount > 0 {
		view.LatencyMS.Avg = round1(s.sumLatencyMS / float64(s.latencyCount))
	}
	return view
}

func round1(v float64) float64 {
	return float64(int(v*10+0.5)) / 10
}
