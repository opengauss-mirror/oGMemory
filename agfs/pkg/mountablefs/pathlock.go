package mountablefs

import (
	"context"
	"encoding/json"
	"fmt"
	"github.com/c4pt0r/agfs/agfs-server/pkg/cachefs"
	cache "github.com/ogmemory/cache-runtime"
	"github.com/ogmemory/cache-runtime/pathlock"
	"time"
)

// ConfigureCacheConsumers is the shared startup order for HTTP and native.
// Validate both consumers before either can create the owned runtime.
func (mfs *MountableFS) ConfigureCacheConsumers(files cachefs.Config, locks pathlock.Config, rc cache.Config) error {
	if err := files.Validate(); err != nil {
		return err
	}
	if err := locks.Validate(); err != nil {
		return err
	}
	if err := mfs.ConfigurePathLock(locks, rc); err != nil {
		return err
	}
	return mfs.ConfigureCache(files, rc)
}

// ConfigurePathLock is called before CacheFS configuration and mounts. Both
// consumers use one runtime; Close remains the mount assembly owner's job.
func (mfs *MountableFS) ConfigurePathLock(c pathlock.Config, rc cache.Config) error {
	if c.Backend != "cache" {
		return nil
	}
	if err := c.Validate(); err != nil {
		return err
	}
	mfs.mu.Lock()
	defer mfs.mu.Unlock()
	if mfs.closing.Load() || mfs.cacheRuntime != nil || len(mfs.GetMounts()) > 0 {
		return fmt.Errorf("configure pathlock before cache and mounts")
	}
	r, err := cache.New(rc)
	if err != nil {
		return err
	}
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	engine, err := pathlock.New(ctx, r, c)
	if err != nil {
		_ = r.Close(ctx)
		return err
	}
	signature, _ := json.Marshal(rc)
	mfs.runtimeConfig = string(signature)
	mfs.cacheRuntime, mfs.ownsCache, mfs.pathLocks = r, true, engine
	return nil
}
func (mfs *MountableFS) PathLock(ctx context.Context, request pathlock.Request) (pathlock.Result, error) {
	mfs.mu.Lock()
	engine := mfs.pathLocks
	closed := mfs.closing.Load()
	mfs.mu.Unlock()
	if closed {
		return pathlock.Result{}, cache.ErrClosed
	}
	if engine == nil {
		return pathlock.Result{}, cache.ErrUnsupported
	}
	return engine.Execute(ctx, request)
}
