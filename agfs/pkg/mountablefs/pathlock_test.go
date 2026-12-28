package mountablefs

import (
	"context"
	"encoding/json"
	"github.com/c4pt0r/agfs/agfs-server/pkg/cachefs"
	"github.com/c4pt0r/agfs/agfs-server/pkg/plugin/api"
	cache "github.com/ogmemory/cache-runtime"
	"github.com/ogmemory/cache-runtime/pathlock"
	"testing"
)

func TestLockAndFileCacheShareOnlyIdenticalRuntime(t *testing.T) {
	rc := cache.Config{Provider: "redis", Params: map[string]interface{}{"endpoints": []string{"redis://127.0.0.1:6379"}}}
	signature, _ := json.Marshal(rc)
	r, err := cache.WithProvider(&testStore{data: map[string][]byte{}}, cache.Config{})
	if err != nil {
		t.Fatal(err)
	}
	defer r.Close(context.Background())
	m := NewMountableFS(api.PoolConfig{})
	m.cacheRuntime = r
	m.pathLocks = &pathlock.Engine{}
	m.runtimeConfig = string(signature)
	config := cachefs.Config{Enabled: true, Namespace: "files", Mounts: []string{"/local"}}
	other := rc
	other.CommandTimeoutMS = 1000
	if err := m.ConfigureCache(config, other); err == nil {
		t.Fatal("different runtime accepted")
	}
	if err := m.ConfigureCache(config, rc); err != nil {
		t.Fatal(err)
	}
	if m.cacheRuntime != r {
		t.Fatal("created a second runtime")
	}
	if err := m.ConfigureCache(config, rc); err == nil {
		t.Fatal("duplicate configuration accepted")
	}
}
func TestNonCachePathLockDoesNotCreateRuntime(t *testing.T) {
	m := NewMountableFS(api.PoolConfig{})
	for _, backend := range []string{"", "filesystem", "other"} {
		if err := m.ConfigurePathLock(pathlock.Config{Backend: backend}, cache.Config{}); err != nil {
			t.Fatal(err)
		}
	}
	if m.cacheRuntime != nil || m.pathLocks != nil {
		t.Fatal("unexpected runtime")
	}
	if _, err := m.PathLock(context.Background(), pathlock.Request{Op: "probe"}); err == nil {
		t.Fatal("disabled lock accepted")
	}
}

func TestConsumerAssemblyValidatesBeforeCreatingRuntime(t *testing.T) {
	for _, tc := range []struct {
		files cachefs.Config
		locks pathlock.Config
	}{
		{files: cachefs.Config{Enabled: true}, locks: pathlock.Config{Backend: "cache", Namespace: "valid"}},
		{files: cachefs.Config{Enabled: true, Namespace: "files", Mounts: []string{"/local"}}, locks: pathlock.Config{Backend: "cache", Namespace: ""}},
	} {
		m := NewMountableFS(api.PoolConfig{})
		if err := m.ConfigureCacheConsumers(tc.files, tc.locks, cache.Config{}); err == nil {
			t.Fatal("invalid config accepted")
		}
		if m.cacheRuntime != nil || m.pathLocks != nil || m.cacheConfig.Enabled {
			t.Fatal("invalid config partially initialized consumers")
		}
	}
	m := NewMountableFS(api.PoolConfig{})
	if err := m.ConfigureCacheConsumers(cachefs.Config{}, pathlock.Config{}, cache.Config{}); err != nil {
		t.Fatal(err)
	}
	if m.cacheRuntime != nil {
		t.Fatal("disabled consumers created runtime")
	}
}
