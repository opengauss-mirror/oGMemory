package main

import (
	"bytes"
	"context"
	"encoding/json"
	"testing"

	"github.com/alicebob/miniredis/v2"
	cache "github.com/ogmemory/cache-runtime"
)

func TestSummaryRetainsFailuresAndLatencyTails(t *testing.T) {
	rows := []requestEvent{
		{DurationNS: 50, Status: "error"},
		{DurationNS: 10, Status: "ok"},
		{DurationNS: 40, Status: "ok"},
		{DurationNS: 20, Status: "ok"},
		{DurationNS: 30, Status: "ok"},
	}
	s := summarize(rows)
	if s.Count != 5 || s.Errors != 1 || s.P50NS != 30 || s.P95NS != 50 || s.P99NS != 50 || s.TotalNS != 150 {
		t.Fatalf("failed requests must remain in latency statistics: %+v", s)
	}
	if rows[0].DurationNS != 50 {
		t.Fatal("summary reordered the raw request events")
	}
}

func TestRequestAttributionKeepsRolesSeparateAndExposesResidual(t *testing.T) {
	tr := newTracer()
	tr.readID.Store("read-1")
	tr.writeID.Store("write-1")
	tr.add("read", "runtime.get", 10, nil)
	tr.add("read", "backend.read", 20, nil)
	tr.add("write", "backend.write", 5, nil)
	read := tr.finish("read-1", "read", 40, nil)
	write := tr.finish("write-1", "write", 8, nil)
	if len(read.Spans) != 2 || read.ResidualNS != 10 || len(write.Spans) != 1 || write.ResidualNS != 3 {
		t.Fatalf("attribution crossed request roles: read=%+v write=%+v", read, write)
	}
	if len(tr.finish("read-1", "read", 0, nil).Spans) != 0 {
		t.Fatal("request traces were retained after collection")
	}
}

func TestBatchEventsKeepUnattributedTime(t *testing.T) {
	server := miniredis.RunT(t)
	rt, err := cache.New(cache.Config{Provider: "redis", CommandTimeoutMS: 1000,
		Params: map[string]interface{}{"endpoints": []string{"redis://" + server.Addr()}}})
	if err != nil {
		t.Fatal(err)
	}
	defer rt.Close(context.Background())
	var raw bytes.Buffer
	r := runner{r: rt, output: json.NewEncoder(&raw), runID: "test", samples: 1, warmup: 1}
	r.batch()
	decoder := json.NewDecoder(&raw)
	for i := 0; i < 4; i++ {
		var event requestEvent
		if err := decoder.Decode(&event); err != nil {
			t.Fatal(err)
		}
		if event.Status != "ok" || len(event.Spans) != 0 || event.DurationNS <= 0 || event.ResidualNS != event.DurationNS {
			t.Fatalf("unattributed MGet time was lost: %+v", event)
		}
	}
}
