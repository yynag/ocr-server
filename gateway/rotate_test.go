package main

import (
	"bytes"
	"encoding/json"
	"testing"
	"time"
)

func TestTakeHeadMovesFrontToTail(t *testing.T) {
	h := newHub(time.Second, newStats())
	a := &workerConn{remote: "a"}
	b := &workerConn{remote: "b"}
	c := &workerConn{remote: "c"}
	h.workers = []*workerConn{a, b, c}

	if got := h.takeHead(); got != a {
		t.Fatalf("head %p", got)
	}
	if len(h.workers) != 3 || h.workers[0] != b || h.workers[1] != c || h.workers[2] != a {
		t.Fatalf("order %s %s %s", h.workers[0].remote, h.workers[1].remote, h.workers[2].remote)
	}
}

func TestTakeHeadEmpty(t *testing.T) {
	h := newHub(time.Second, newStats())
	if h.takeHead() != nil {
		t.Fatal("empty list returned a node")
	}
	res := h.submit("x")
	if res.Status != 503 || res.Text != "OCR 节点未连接" {
		t.Fatalf("status=%d text=%s", res.Status, res.Text)
	}
}

func TestSnapshotNodesEmptyArray(t *testing.T) {
	s := newStats()
	body, err := json.Marshal(s.snapshot())
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.Contains(body, []byte(`"节点":[]`)) {
		t.Fatalf("empty nodes encoded as %s", body)
	}
	for _, old := range []string{`"started_at"`, `"worker"`, `"requests"`, `"latency_ms"`} {
		if bytes.Contains(body, []byte(old)) {
			t.Fatalf("old key %s still in %s", old, body)
		}
	}

	at := time.Date(2026, 9, 17, 7, 1, 0, 0, time.UTC)
	s.onWorkerConnect("1.2.3.4:56789", at)
	later := at.Add(time.Second)
	s.onWorkerConnect("1.2.3.4:56790", later)
	body, err = json.Marshal(s.snapshot())
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.Contains(body, []byte(`"地址":"1.2.3.4:56789"`)) || !bytes.Contains(body, []byte(`"接入时间":"2026-09-17T07:01:00Z"`)) {
		t.Fatalf("node view %s", body)
	}
	s.onWorkerDisconnect("1.2.3.4:56789", at)
	body, err = json.Marshal(s.snapshot())
	if err != nil {
		t.Fatal(err)
	}
	if bytes.Contains(body, []byte(`56789`)) || !bytes.Contains(body, []byte(`56790`)) {
		t.Fatalf("disconnect removed wrong node %s", body)
	}
}
