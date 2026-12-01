package cachefs

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"runtime"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/c4pt0r/agfs/agfs-server/pkg/filesystem"
	"github.com/c4pt0r/agfs/agfs-server/pkg/plugins/memfs"
)

// Read the public JSON surface so missing observations fail as assertions.
func observations(t *testing.T, f *FS) map[string]uint64 {
	t.Helper()
	b, err := json.Marshal(f.Stats())
	if err != nil {
		t.Fatal(err)
	}
	var fields map[string]json.RawMessage
	if err := json.Unmarshal(b, &fields); err != nil {
		t.Fatal(err)
	}
	got := make(map[string]uint64, len(fields))
	for key, value := range fields {
		if key == "TimingEnabled" {
			continue
		}
		var n uint64
		if err := json.Unmarshal(value, &n); err != nil {
			t.Fatalf("counter %s: %v", key, err)
		}
		got[key] = n
	}
	return got
}

func enableObservationTiming(t *testing.T, f *FS) {
	t.Helper()
	if err := json.Unmarshal([]byte(`{"observe_timing":true}`), &f.cfg); err != nil {
		t.Fatal(err)
	}
}

func expectObservationTiming(t *testing.T, f *FS, want bool) {
	t.Helper()
	b, err := json.Marshal(f.Stats())
	if err != nil {
		t.Fatal(err)
	}
	var metadata struct{ TimingEnabled *bool }
	if err := json.Unmarshal(b, &metadata); err != nil {
		t.Fatal(err)
	}
	if metadata.TimingEnabled == nil || *metadata.TimingEnabled != want {
		t.Fatalf("TimingEnabled should be %t: %s", want, b)
	}
}

func TestObservationTimingDefaultsOff(t *testing.T) {
	f, _, _, _ := fixture(t)
	write(t, f, "/x", "data")
	read(t, f, "/x", "data")
	read(t, f, "/x", "data")
	_, _ = f.ReadDir("/")
	_, _ = f.ReadDirFresh("/")
	w, err := f.OpenWrite("/y")
	if err != nil {
		t.Fatal(err)
	}
	if err := w.Close(); err != nil {
		t.Fatal(err)
	}
	got := observations(t, f)
	if got["ReadLockCalls"] != 4 || got["BackendReadCalls"] != 3 || got["MutationLockCalls"] != 2 || got["BypassUser"] != 1 {
		t.Fatalf("default call counters missing: %+v", got)
	}
	for _, key := range []string{"ReadLockWaitNs", "MutationLockWaitNs", "BackendReadNs"} {
		if got[key] != 0 {
			t.Errorf("default %s should remain zero: %d", key, got[key])
		}
	}
	expectObservationTiming(t, f, false)
}

func TestObservationBypassReasons(t *testing.T) {
	for _, tc := range []struct {
		name, path, reason string
		setup              func(*FS)
	}{
		{"writer", "/x.lock", "BypassWriterActive", func(f *FS) { f.startWriter() }},
		{"disabled-priority", "/x.lock", "BypassDisabled", func(f *FS) { f.Disable(); f.startWriter() }},
		{"unavailable", "/x.lock", "BypassUnavailable", func(f *FS) { f.uncertainWriter = true }},
		{"mandatory", "/x.lock", "BypassPolicyMandatory", nil},
		{"default", "/.x.create-token", "BypassPolicyDefault", nil},
		{"user", "/x", "BypassUser", func(f *FS) { f.cfg.BypassPrefixes = []string{"/local/x"} }},
		{"ineligible", "/" + strings.Repeat("x", maxPathBytes), "BypassIneligible", nil},
		{"destructive", "/x", "BypassIneligible", func(f *FS) { f.backend = &metaFS{FileSystem: f.backend, destructive: true} }},
		{"flight-limit", "/x", "BypassIneligible", func(f *FS) {
			for i := 0; i < maxFlights; i++ {
				f.flights[fmt.Sprint(i)] = &flight{}
			}
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f, _, _, _ := fixture(t)
			if tc.setup != nil {
				tc.setup(f)
			}
			t.Cleanup(func() {
				if f.writers > 0 {
					f.endWriter(nil)
				}
			})
			_, _ = f.Read(tc.path, 0, -1)
			got := observations(t, f)
			if got[tc.reason] != 1 || got["Bypasses"] != 1 {
				t.Fatalf("expected one %s bypass: %+v", tc.reason, got)
			}
			var reasons uint64
			for _, key := range []string{"BypassWriterActive", "BypassDisabled", "BypassUnavailable", "BypassPolicyMandatory", "BypassPolicyDefault", "BypassUser", "BypassIneligible"} {
				reasons += got[key]
			}
			if reasons != 1 {
				t.Fatalf("bypass reasons overlap: %+v", got)
			}
		})
	}
}

func TestObservationPhysicalReads(t *testing.T) {
	f, _, s, _ := fixture(t)
	write(t, f, "/x", "data")
	read(t, f, "/x", "data")
	read(t, f, "/x", "data")
	_, _ = f.ReadDir("/")
	_, _ = f.ReadDir("/")
	_, _ = f.Read("/x", 1, 2) // Partial reads never enter the full-read cache.
	_, _ = f.ReadDirFresh("/")
	got := observations(t, f)
	if got["ReadLockCalls"] != 6 || got["BackendReadCalls"] != 3 || got["BypassUser"] != 1 {
		t.Fatalf("cache hits, partial read, or explicit fresh read miscounted: %+v", got)
	}
	s.mu.Lock()
	s.failGet = true
	s.mu.Unlock()
	_, _ = f.Read("/missing", 0, -1) // Runtime failure falls back to one physical read.
	_, _ = f.ReadDir("/missing")     // Unavailable mount still observes backend calls.
	after := observations(t, f)
	if after["BackendReadCalls"]-got["BackendReadCalls"] != 2 || after["BypassUnavailable"] != 1 {
		t.Fatalf("fallback calls miscounted: %+v", after)
	}
}

func TestObservationBackendErrors(t *testing.T) {
	for _, timing := range []bool{false, true} {
		t.Run(fmt.Sprint(timing), func(t *testing.T) {
			f, _, _, _ := fixture(t)
			if timing {
				enableObservationTiming(t, f)
			}
			for _, operation := range []struct {
				name string
				read func() error
			}{
				{"Read", func() error { _, err := f.Read("/missing", 0, -1); return err }},
				{"ReadDir", func() error { _, err := f.ReadDir("/missing"); return err }},
				{"ReadDirFresh", func() error { _, err := f.ReadDirFresh("/missing"); return err }},
			} {
				before := f.Stats()
				if err := operation.read(); err == nil {
					t.Fatalf("%s accepted missing backend path", operation.name)
				}
				after := f.Stats()
				if after.BackendReadCalls != before.BackendReadCalls+1 {
					t.Fatalf("%s error call count: before=%+v after=%+v", operation.name, before, after)
				}
				if (timing && after.BackendReadNs <= before.BackendReadNs) ||
					(!timing && after.BackendReadNs != 0) {
					t.Fatalf("%s error timing: before=%+v after=%+v", operation.name, before, after)
				}
			}
		})
	}
}

func TestObservationHandleBypassAndMutationCalls(t *testing.T) {
	f, _, _, _ := fixture(t)
	f.backend = memfs.NewMemoryFS()
	write(t, f, "/x", "data")
	h, err := Wrap(f).(filesystem.HandleFS).OpenHandle("/x", filesystem.O_RDWR, 0644)
	if err != nil {
		t.Fatal(err)
	}
	read(t, f, "/x", "data")
	if err := h.Close(); err != nil {
		t.Fatal(err)
	}
	w, err := f.OpenWrite("/y")
	if err != nil {
		t.Fatal(err)
	}
	if err := w.Close(); err != nil {
		t.Fatal(err)
	}
	end, err := f.BeginScopedWrite()
	if err != nil {
		t.Fatal(err)
	}
	end()
	got := observations(t, f)
	if got["MutationLockCalls"] != 4 || got["BypassWriterActive"] != 1 {
		t.Fatalf("writer activation miscounted: %+v", got)
	}
	if err := f.Close(); err != nil {
		t.Fatal(err)
	}
	if observations(t, f)["MutationLockCalls"] != 4 {
		t.Fatal("shutdown counted as a mutation")
	}
}

func waitObservation(t *testing.T, f *FS, key string, want uint64) {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for observations(t, f)[key] != want {
		if time.Now().After(deadline) {
			t.Fatalf("waiting for %s=%d: %+v", key, want, f.Stats())
		}
		runtime.Gosched()
	}
}

func waitObservationSignal(t *testing.T, f *FS, signal <-chan struct{}, description string) {
	t.Helper()
	select {
	case <-signal:
	case <-time.After(5 * time.Second):
		t.Fatalf("waiting for %s: %+v", description, f.Stats())
	}
}

type observationReadResult struct {
	data []byte
	err  error
}

func waitObservationRead(t *testing.T, f *FS, results <-chan observationReadResult, description string) {
	t.Helper()
	select {
	case result := <-results:
		if result.err != nil && !errors.Is(result.err, io.EOF) {
			t.Error(result.err)
			return
		}
		if string(result.data) != "data" {
			t.Errorf("/x: got %q want %q", result.data, "data")
		}
	case <-time.After(5 * time.Second):
		t.Fatalf("waiting for %s: %+v", description, f.Stats())
	}
}

func TestObservationContendedLocks(t *testing.T) {
	f, _, _, _ := fixture(t)
	enableObservationTiming(t, f)
	expectObservationTiming(t, f, true)
	write(t, f, "/x", "data")
	before := observations(t, f)
	readDone := make(chan observationReadResult, 1)
	func() {
		f.ops.Lock()
		defer f.ops.Unlock()
		go func() {
			data, err := f.Read("/x", 0, -1)
			readDone <- observationReadResult{data: data, err: err}
		}()
		waitObservation(t, f, "ReadLockCalls", 1)
		blocked := observations(t, f)
		if blocked["BackendReadCalls"] != 0 || blocked["ReadLockWaitNs"] != before["ReadLockWaitNs"] {
			t.Fatalf("blocked read recorded backend work or completed wait: %+v", blocked)
		}
	}()
	waitObservationRead(t, f, readDone, "contended read completion")
	afterRead := observations(t, f)
	if afterRead["ReadLockWaitNs"] <= before["ReadLockWaitNs"] {
		t.Fatal("completed read wait was not recorded")
	}
	done := make(chan struct{})
	func() {
		f.ops.RLock()
		defer f.ops.RUnlock()
		go func() { defer close(done); _ = f.Create("/y") }()
		waitObservation(t, f, "MutationLockCalls", 2)
		if observations(t, f)["MutationLockWaitNs"] != afterRead["MutationLockWaitNs"] {
			t.Fatal("blocked mutation recorded completed wait")
		}
	}()
	waitObservationSignal(t, f, done, "contended mutation completion")
	if observations(t, f)["MutationLockWaitNs"] <= afterRead["MutationLockWaitNs"] {
		t.Fatal("completed mutation wait was not recorded")
	}
}

func TestObservationCoalescedBackendCalls(t *testing.T) {
	for _, oversized := range []bool{false, true} {
		t.Run(fmt.Sprint(oversized), func(t *testing.T) {
			f, b, _, _ := fixture(t)
			enableObservationTiming(t, f)
			expectObservationTiming(t, f, true)
			if oversized {
				f.cfg.MaxFileSizeBytes = 1
			}
			write(t, f, "/x", "data")
			b.block, b.started = make(chan struct{}), make(chan struct{})
			release := sync.OnceFunc(func() { close(b.block) })
			t.Cleanup(release) // Unblock reads before fixture cleanup closes f.
			done := make(chan observationReadResult, 2)
			for i := 0; i < 2; i++ {
				go func() {
					data, err := f.Read("/x", 0, -1)
					done <- observationReadResult{data: data, err: err}
				}()
			}
			waitObservationSignal(t, f, b.started, "backend read start")
			waitObservation(t, f, "Coalesced", 1)
			blocked := observations(t, f)
			if blocked["BackendReadCalls"] != 1 || blocked["BackendReadNs"] != 0 {
				t.Fatalf("blocked backend operation miscounted: %+v", blocked)
			}
			release()
			waitObservationRead(t, f, done, "first coalesced read completion")
			waitObservationRead(t, f, done, "second coalesced read completion")
			want := uint64(1)
			if oversized {
				want = 2
			}
			if got := observations(t, f); got["BackendReadCalls"] != want || got["ReadLockCalls"] != 2 || got["BackendReadNs"] <= blocked["BackendReadNs"] {
				t.Fatalf("shared or unshared backend invocation count: %+v", got)
			}
		})
	}
}
