// cachefsbench measures CacheFS policy costs against disposable LocalFS data and
// a real Redis. It does not measure the memory API, HTTP, or model inference.
package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"math"
	"net/url"
	"os"
	"path/filepath"
	"runtime"
	"slices"
	"sync"
	"sync/atomic"
	"syscall"
	"time"

	"github.com/c4pt0r/agfs/agfs-server/pkg/cachefs"
	"github.com/c4pt0r/agfs/agfs-server/pkg/filesystem"
	"github.com/c4pt0r/agfs/agfs-server/pkg/mountablefs"
	"github.com/c4pt0r/agfs/agfs-server/pkg/plugin"
	"github.com/c4pt0r/agfs/agfs-server/pkg/plugin/api"
	"github.com/c4pt0r/agfs/agfs-server/pkg/plugins/localfs"
	cache "github.com/ogmemory/cache-runtime"
)

type span struct {
	Name       string `json:"name"`
	DurationNS int64  `json:"duration_ns"`
	Status     string `json:"status"`
}

type requestEvent struct {
	RequestID  string `json:"request_id"`
	Operation  string `json:"operation"`
	DurationNS int64  `json:"duration_ns"`
	Status     string `json:"status"`
	Spans      []span `json:"leaf_spans"`
	ResidualNS int64  `json:"residual_ns"`
}

type tracer struct {
	readID, writeID atomic.Value
	mu              sync.Mutex
	spans           map[string][]span
	gate            atomic.Pointer[readGate]
}

type readGate struct{ entered, release chan struct{} }

func newTracer() *tracer {
	t := &tracer{spans: map[string][]span{}}
	t.readID.Store("")
	t.writeID.Store("")
	return t
}

func (t *tracer) add(role, name string, elapsed int64, err error) {
	id := t.readID.Load().(string)
	if role == "write" {
		id = t.writeID.Load().(string)
	}
	if id != "" {
		status := "ok"
		if err != nil && !errors.Is(err, io.EOF) {
			status = "error"
		}
		t.mu.Lock()
		t.spans[id] = append(t.spans[id], span{name, elapsed, status})
		t.mu.Unlock()
	}
}

func (t *tracer) finish(id, operation string, elapsed int64, err error) requestEvent {
	t.mu.Lock()
	spans := t.spans[id]
	delete(t.spans, id)
	t.mu.Unlock()
	residual := elapsed
	for _, s := range spans {
		residual -= s.DurationNS
	}
	status := "ok"
	if err != nil && !errors.Is(err, io.EOF) {
		status = "error"
	}
	return requestEvent{id, operation, elapsed, status, spans, residual}
}

// These wrappers observe call boundaries. Runtime time includes its dispatch,
// budget and transport; it is not presented as Redis server execution time.
type observedRuntime struct {
	cache.Runtime
	t *tracer
}

func (r observedRuntime) GetNonEmpty(ctx context.Context, key string, limit int) (cache.Value, error) {
	start := time.Now()
	v, err := cache.GetNonEmpty(ctx, r.Runtime, key, limit)
	r.t.add("read", "runtime.get", time.Since(start).Nanoseconds(), err)
	return v, err
}
func (r observedRuntime) Set(ctx context.Context, key string, data []byte, ttl time.Duration) error {
	start := time.Now()
	err := r.Runtime.Set(ctx, key, data, ttl)
	r.t.add("read", "runtime.set", time.Since(start).Nanoseconds(), err)
	return err
}
func (r observedRuntime) Delete(ctx context.Context, keys []string) (uint64, error) {
	start := time.Now()
	n, err := r.Runtime.Delete(ctx, keys)
	r.t.add("write", "runtime.delete", time.Since(start).Nanoseconds(), err)
	return n, err
}

type observedLocal struct {
	*localfs.LocalFS
	t *tracer
}

func (f *observedLocal) Read(p string, offset, size int64) ([]byte, error) {
	start := time.Now()
	if gate := f.t.gate.Load(); gate != nil && p == "/body" {
		close(gate.entered)
		<-gate.release
	}
	b, err := f.LocalFS.Read(p, offset, size)
	f.t.add("read", "backend.read", time.Since(start).Nanoseconds(), err)
	return b, err
}
func (f *observedLocal) ReadDir(p string) ([]filesystem.FileInfo, error) {
	start := time.Now()
	entries, err := f.LocalFS.ReadDir(p)
	f.t.add("read", "backend.readdir", time.Since(start).Nanoseconds(), err)
	return entries, err
}
func (f *observedLocal) Write(p string, data []byte, offset int64, flags filesystem.WriteFlag) (int64, error) {
	start := time.Now()
	n, err := f.LocalFS.Write(p, data, offset, flags)
	f.t.add("write", "backend.write", time.Since(start).Nanoseconds(), err)
	return n, err
}

type observedPlugin struct {
	plugin.ServicePlugin
	t    *tracer
	once sync.Once
	fs   filesystem.FileSystem
}

func (p *observedPlugin) GetFileSystem() filesystem.FileSystem {
	p.once.Do(func() { p.fs = &observedLocal{p.ServicePlugin.GetFileSystem().(*localfs.LocalFS), p.t} })
	return p.fs
}

type summary struct {
	Count, Errors                int
	P50NS, P95NS, P99NS, TotalNS int64
	BackendReads, RuntimeGets    int
	RuntimeSets, RuntimeDeletes  int
}

func summarize(rows []requestEvent) summary {
	s := summary{Count: len(rows)}
	durations := make([]int64, len(rows))
	for i, r := range rows {
		durations[i] = r.DurationNS
		s.TotalNS += r.DurationNS
		if r.Status != "ok" {
			s.Errors++
		}
		for _, span := range r.Spans {
			switch span.Name {
			case "backend.read", "backend.readdir":
				s.BackendReads++
			case "runtime.get":
				s.RuntimeGets++
			case "runtime.set":
				s.RuntimeSets++
			case "runtime.delete":
				s.RuntimeDeletes++
			}
		}
	}
	slices.Sort(durations)
	if len(durations) != 0 {
		quantile := func(q float64) int64 { return durations[int(math.Ceil(q*float64(len(durations))))-1] }
		s.P50NS, s.P95NS, s.P99NS = quantile(.50), quantile(.95), quantile(.99)
	}
	return s
}

type phaseResult struct {
	Scenario, Phase, Operation   string
	Repeat                       int
	Concurrency                  int
	Summary                      summary
	CacheStatsDelta              map[string]uint64
	WallNS, CPUNS                int64
	AllocatedBytes, PeakRSSBytes uint64
}

type resource struct {
	wall  time.Time
	cpu   int64
	alloc uint64
}

func resources() (resource, uint64) {
	var usage syscall.Rusage
	check(syscall.Getrusage(syscall.RUSAGE_SELF, &usage))
	var mem runtime.MemStats
	runtime.ReadMemStats(&mem)
	rss := uint64(usage.Maxrss)
	if runtime.GOOS == "linux" {
		rss *= 1024
	}
	return resource{time.Now(), usage.Utime.Nano() + usage.Stime.Nano(), mem.TotalAlloc}, rss
}

type harness struct {
	m    *mountablefs.MountableFS
	t    *tracer
	root string
}

var payload = bytes.Repeat([]byte{0, 1, 127, 255}, 1024)

func newHarness(r cache.Runtime, namespace string, enabled, observeTiming bool) *harness {
	root, err := os.MkdirTemp("", "ogmem-cachefs-bench-")
	check(err)
	check(os.Mkdir(filepath.Join(root, "list"), 0755))
	for i := 0; i < 128; i++ {
		check(os.WriteFile(filepath.Join(root, "list", fmt.Sprintf("entry-%03d", i)), payload[:128], 0644))
	}
	check(os.WriteFile(filepath.Join(root, "list", "control"), payload[:128], 0644))
	for _, name := range []string{"body", "other"} {
		check(os.WriteFile(filepath.Join(root, name), payload, 0644))
	}
	t := newTracer()
	m := mountablefs.NewMountableFS(api.PoolConfig{})
	if enabled {
		// JSON also lets the same driver build against the older baseline,
		// whose Config has no timing switch (only false is used there).
		data, err := json.Marshal(map[string]interface{}{"enabled": true, "namespace": namespace,
			"mounts": []string{"/data"}, "observe_timing": observeTiming})
		check(err)
		var config cachefs.Config
		check(json.Unmarshal(data, &config))
		check(m.UseCache(config, observedRuntime{r, t}))
	}
	m.RegisterPluginFactory("localfs", func() plugin.ServicePlugin {
		return &observedPlugin{ServicePlugin: localfs.NewLocalFSPlugin(), t: t}
	})
	check(m.MountPlugin("localfs", "/data", map[string]interface{}{"local_dir": root}))
	if enabled {
		data, err := json.Marshal(m.CacheStats()["/data"])
		check(err)
		var state map[string]json.RawMessage
		check(json.Unmarshal(data, &state))
		var active bool
		if field, exists := state["TimingEnabled"]; exists {
			check(json.Unmarshal(field, &active))
		}
		if active != observeTiming {
			panic("requested timing mode was not applied")
		}
	}
	return &harness{m, t, root}
}

func (h *harness) close() {
	check(h.m.Close(context.Background()))
	check(os.RemoveAll(h.root))
}

func (h *harness) stats() map[string]uint64 {
	b, err := json.Marshal(h.m.CacheStats()["/data"])
	check(err)
	var fields map[string]json.RawMessage
	check(json.Unmarshal(b, &fields))
	out := map[string]uint64{}
	for name, value := range fields {
		if name == "TimingEnabled" {
			continue
		}
		var count uint64
		check(json.Unmarshal(value, &count))
		out[name] = count
	}
	return out
}

func difference(before, after map[string]uint64) map[string]uint64 {
	out := map[string]uint64{}
	for key, value := range after {
		out[key] = value - before[key]
	}
	return out
}

func (h *harness) read(directory bool) (int64, error) {
	start := time.Now()
	if directory {
		entries, err := h.m.ReadDir("/data/list")
		elapsed := time.Since(start).Nanoseconds()
		if err == nil && len(entries) != 129 {
			return elapsed, fmt.Errorf("directory count: %d", len(entries))
		}
		return elapsed, err
	}
	b, err := h.m.Read("/data/body", 0, -1)
	elapsed := time.Since(start).Nanoseconds()
	if err == nil || errors.Is(err, io.EOF) {
		if !bytes.Equal(b, payload) {
			return elapsed, errors.New("file content mismatch")
		}
		return elapsed, nil
	}
	return elapsed, err
}

func (h *harness) write(directory bool) {
	path, data := "/data/body", payload
	if directory {
		path, data = "/data/list/control", payload[:128]
	}
	_, err := h.m.Write(path, data, -1, filesystem.WriteFlagCreate|filesystem.WriteFlagTruncate)
	check(err)
}

type runner struct {
	r                                    cache.Runtime
	output                               *json.Encoder
	results                              []phaseResult
	runID                                string
	samples, slowSamples, warmup, repeat int
	observeTiming                        bool
}

func (r *runner) save(h *harness, scenario, phase string, rows []requestEvent, before map[string]uint64, start resource, concurrency int) {
	end, rss := resources()
	after := map[string]uint64{}
	if h != nil {
		after = h.stats()
	}
	// Emit after timing. The raw request row embeds its joined, non-overlapping
	// leaf spans; cold setup and correctness checks are outside the API duration.
	byOperation := map[string][]requestEvent{}
	for _, row := range rows {
		check(r.output.Encode(struct {
			RunID, Scenario, Phase string
			Repeat                 int
			requestEvent
		}{r.runID, scenario, phase, r.repeat, row}))
		byOperation[row.Operation] = append(byOperation[row.Operation], row)
	}
	for operation, requests := range byOperation {
		result := phaseResult{scenario, phase, operation, r.repeat, concurrency, summarize(requests), difference(before, after), end.wall.Sub(start.wall).Nanoseconds(), end.cpu - start.cpu, end.alloc - start.alloc, rss}
		r.results = append(r.results, result)
		check(json.NewEncoder(os.Stdout).Encode(result))
	}
	if difference(before, after)["Failures"] != 0 {
		panic("CacheFS provider failures invalidate the performance comparison")
	}
}

func (r *runner) reads(h *harness, scenario, phase string, directory, cold bool, wantBackend bool) {
	for i := 0; i < r.warmup; i++ {
		_, err := h.read(directory)
		check(err)
	}
	before := h.stats()
	start, _ := resources()
	rows := make([]requestEvent, 0, r.samples)
	for i := 0; i < r.samples; i++ {
		if cold {
			h.write(directory)
		}
		id := fmt.Sprintf("%s/%d/%s/%s/%d", r.runID, r.repeat, scenario, phase, i)
		h.t.readID.Store(id)
		elapsed, err := h.read(directory)
		h.t.readID.Store("")
		operation := "read"
		if directory {
			operation = "readdir"
		}
		row := h.t.finish(id, operation, elapsed, err)
		rows = append(rows, row)
		if err != nil {
			r.save(h, scenario, phase, rows, before, start, 1)
			check(err)
		}
	}
	s := summarize(rows)
	want := 0
	if wantBackend {
		want = r.samples
	}
	if s.BackendReads != want {
		panic(fmt.Sprintf("%s/%s measured %d backend reads, want %d", scenario, phase, s.BackendReads, want))
	}
	r.save(h, scenario, phase, rows, before, start, 1)
}

func (r *runner) ordinary(enabled bool) {
	mode := "off"
	if enabled {
		mode = "on"
	}
	h := newHarness(r.r, fmt.Sprintf("%s-%d-%s", r.runID, r.repeat, mode), enabled, r.observeTiming)
	defer h.close()
	for _, directory := range []bool{false, true} {
		kind := "file"
		if directory {
			kind = "directory"
		}
		r.reads(h, mode+"-"+kind, "warm", directory, false, !enabled)
		if enabled {
			r.reads(h, mode+"-"+kind, "cold", directory, true, true)
		}
	}
}

func (r *runner) writerAndTopology() {
	h := newHarness(r.r, fmt.Sprintf("%s-%d-policy", r.runID, r.repeat), true, r.observeTiming)
	defer h.close()
	r.reads(h, "writable-stream", "before_open", false, false, false)
	w, err := h.m.OpenWrite("/data/held")
	check(err)
	func() {
		defer func() { check(w.Close()) }()
		r.reads(h, "writable-stream", "held", false, false, true)
	}()
	r.reads(h, "writable-stream", "after_close", false, false, false)
	r.reads(h, "localfs-topology", "one_mount", false, false, false)
	other, err := os.MkdirTemp("", "ogmem-cachefs-other-")
	check(err)
	defer os.RemoveAll(other)
	check(h.m.MountPlugin("localfs", "/other", map[string]interface{}{"local_dir": other}))
	r.reads(h, "localfs-topology", "two_mounts", false, false, true)
	check(h.m.Unmount("/other"))
	r.reads(h, "localfs-topology", "after_unmount", false, false, true)
}

func (r *runner) slowRead(enabled bool) {
	mode := "off"
	if enabled {
		mode = "on"
	}
	h := newHarness(r.r, fmt.Sprintf("%s-%d-slow-%s", r.runID, r.repeat, mode), enabled, r.observeTiming)
	defer h.close()
	before := h.stats()
	start, _ := resources()
	rows := make([]requestEvent, 0, r.slowSamples*2)
	for i := 0; i < r.slowSamples; i++ {
		h.write(false)
		gate := &readGate{make(chan struct{}), make(chan struct{})}
		h.t.gate.Store(gate)
		id := fmt.Sprintf("%s/%d/slow-%s/%d", r.runID, r.repeat, mode, i)
		h.t.readID.Store(id + "/read")
		h.t.writeID.Store(id + "/write")
		readDone, writeDone := make(chan requestEvent, 1), make(chan requestEvent, 1)
		go func() {
			elapsed, err := h.read(false)
			readDone <- h.t.finish(id+"/read", "read", elapsed, err)
		}()
		select {
		case <-gate.entered:
		case <-time.After(5 * time.Second):
			close(gate.release)
			panic("slow read never entered backend")
		}
		writeEntered := make(chan struct{})
		go func() {
			begin := time.Now()
			close(writeEntered)
			_, err := h.m.Write("/data/other", payload, -1, filesystem.WriteFlagTruncate)
			writeDone <- h.t.finish(id+"/write", "write", time.Since(begin).Nanoseconds(), err)
		}()
		<-writeEntered
		// Injection is BEFORE LocalFS's own mutex, isolating the additional
		// CacheFS serialization. It is not a claim about physical disk latency.
		time.Sleep(20 * time.Millisecond)
		close(gate.release)
		for _, done := range []chan requestEvent{readDone, writeDone} {
			select {
			case row := <-done:
				rows = append(rows, row)
			case <-time.After(5 * time.Second):
				panic("paired read/write did not drain")
			}
		}
		h.t.gate.Store(nil)
		h.t.readID.Store("")
		h.t.writeID.Store("")
	}
	r.save(h, "slow-read-"+mode, "read_and_unrelated_write", rows, before, start, 2)
	if summarize(rows).Errors != 0 {
		panic("slow-read correctness failure")
	}
}

func (r *runner) batch() {
	ctx := context.Background()
	keys := make([]string, 128)
	for i := range keys {
		keys[i] = fmt.Sprintf("ogmem:bench:%s:%d", r.runID, i)
		check(r.r.Set(ctx, keys[i], payload[:128], time.Minute))
	}
	defer func() { _, err := r.r.Delete(ctx, keys); check(err) }()
	for _, size := range []int{1, 8, 32, 128} {
		call := func() (int64, error) {
			begin := time.Now()
			values, err := r.r.MGet(ctx, keys[:size])
			elapsed := time.Since(begin).Nanoseconds()
			if err != nil {
				return elapsed, err
			}
			if len(values) != size {
				return elapsed, errors.New("MGet result count")
			}
			for _, v := range values {
				if !v.Found || !bytes.Equal(v.Data, payload[:128]) {
					return elapsed, errors.New("MGet result content")
				}
			}
			return elapsed, nil
		}
		for i := 0; i < r.warmup; i++ {
			_, err := call()
			check(err)
		}
		start, _ := resources()
		rows := make([]requestEvent, 0, r.samples)
		for i := 0; i < r.samples; i++ {
			elapsed, err := call()
			status := "ok"
			if err != nil {
				status = "error"
			}
			rows = append(rows, requestEvent{RequestID: fmt.Sprintf("%s/%d/mget-%d/%d", r.runID, r.repeat, size, i), Operation: "mget", DurationNS: elapsed, Status: status, ResidualNS: elapsed})
		}
		r.save(nil, fmt.Sprintf("mget-%d", size), "warm", rows, nil, start, 1)
		if summarize(rows).Errors != 0 {
			panic("batch correctness failure")
		}
	}
}

func check(err error) {
	if err != nil {
		panic(err)
	}
}

func main() {
	endpoint := flag.String("redis", "", "disposable Redis URL; no FLUSHDB is issued")
	out := flag.String("out", "", "new output directory")
	revision := flag.String("revision", "", "source revision and dirty-patch identity")
	samples := flag.Int("samples", 200, "measured requests per ordinary/batch phase")
	slow := flag.Int("slow-samples", 20, "paired slow-read/write requests per phase")
	warmup := flag.Int("warmup", 10, "unmeasured warmup calls")
	repeats := flag.Int("repeats", 3, "repeat all scenarios with new LocalFS data")
	observeTiming := flag.Bool("observe-timing", false, "enable optional CacheFS lock/backend timing")
	flag.Parse()
	if *endpoint == "" || *out == "" || *revision == "" || *samples < 1 || *slow < 1 || *warmup < 1 || *repeats < 1 {
		flag.Usage()
		os.Exit(2)
	}
	check(os.Mkdir(*out, 0755))
	file, err := os.Create(filepath.Join(*out, "request_events.jsonl"))
	check(err)
	defer file.Close()
	u, err := url.Parse(*endpoint)
	check(err)
	u.User = nil
	queryOmitted := u.RawQuery != ""
	u.RawQuery, u.Fragment = "", ""
	runID := fmt.Sprintf("%d", time.Now().UnixNano())
	config := map[string]interface{}{
		"run_id": runID, "revision": *revision, "timestamp_utc": time.Now().UTC().Format(time.RFC3339Nano),
		"scope": "in-process MountableFS/LocalFS and CacheRuntime component benchmark; not HTTP or memory-service E2E",
		"go":    runtime.Version(), "os": runtime.GOOS, "arch": runtime.GOARCH, "cpus": runtime.NumCPU(), "gomaxprocs": runtime.GOMAXPROCS(0),
		"redis": u.String(), "samples": *samples, "slow_samples": *slow, "warmup": *warmup, "repeats": *repeats,
		"endpoint_query_omitted": queryOmitted,
		"file_bytes":             len(payload), "directory_entries": 129, "directory_file_bytes": 128,
		"observe_timing":         *observeTiming,
		"slow_read_injection_ms": 20, "injection_location": "before LocalFS's internal read mutex",
		"concurrency": "1 except paired slow read/unrelated write (2)", "model_mode": "not-applicable; no models invoked",
		"timeout_ms": 1000, "max_inflight": 32, "cache_file_ttl_seconds": 300, "cache_dir_ttl_seconds": 30,
		"isolation":                 "new LocalFS directories and random cache namespace per harness; owned KV keys deleted; CacheFS keys expire by TTL",
		"cache_cold":                "CacheFS-invalidated before each read; OS page cache is not flushed",
		"timing":                    "monotonic API wall, serial runtime/backend boundary spans; positive residual includes tracing/FS overhead/lock wait",
		"resources":                 "process CPU/allocations include driver and cold setup; MaxRSS is process lifetime high-water mark; same-phase resource/stat deltas repeat across operations and must not be summed",
		"mget_internal_attribution": "not available; MGet rows contain only verified public Runtime wall time, with internal work left in the residual",
		"unavailable_collectors":    []string{"Redis server internal spans", "physical disk cold-cache control"},
		"external_collectors":       "PMU and Redis INFO are optional caller-managed collectors; consult the experiment wrapper artifacts",
	}
	b, err := json.MarshalIndent(config, "", "  ")
	check(err)
	check(os.WriteFile(filepath.Join(*out, "run_config.json"), b, 0644))
	runtimeOwner, err := cache.New(cache.Config{Provider: "redis", CommandTimeoutMS: 1000, MaxInflight: 32, Params: map[string]interface{}{"endpoints": []string{*endpoint}, "pool_size": 32}})
	check(err)
	defer func() { check(runtimeOwner.Close(context.Background())) }()
	check(runtimeOwner.Ping(context.Background()))
	r := &runner{r: runtimeOwner, output: json.NewEncoder(file), runID: runID, samples: *samples, slowSamples: *slow, warmup: *warmup, observeTiming: *observeTiming}
	for i := 1; i <= *repeats; i++ {
		r.repeat = i
		r.ordinary(false)
		r.ordinary(true)
		r.writerAndTopology()
		r.slowRead(false)
		r.slowRead(true)
		r.batch()
	}
	b, err = json.MarshalIndent(r.results, "", "  ")
	check(err)
	check(os.WriteFile(filepath.Join(*out, "summary.json"), b, 0644))
}
