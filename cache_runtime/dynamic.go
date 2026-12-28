//go:build cgo && (linux || darwin)

package cacheruntime

/*
#cgo linux LDFLAGS: -ldl -lpthread
#include <stdlib.h>
#include "dynamic_native.h"
*/
import "C"
import (
	"context"
	"encoding/json"
	"fmt"
	"time"
	"unsafe"
)

type dynamicProvider struct{ native *C.NativeCache }

func nativeError(s C.int) error {
	if s == C.OV_CACHE_STATUS_OK {
		return nil
	}
	switch s {
	case C.OV_CACHE_STATUS_TIMEOUT:
		return context.DeadlineExceeded
	case C.OV_CACHE_STATUS_INVALID_ARGUMENT:
		return ErrInvalidArgument
	case C.OV_CACHE_STATUS_INVALID_DATA:
		return ErrInvalidData
	case C.OV_CACHE_STATUS_UNSUPPORTED_OPERATION:
		return ErrUnsupported
	}
	return fmt.Errorf("%w: native status %d", ErrUnavailable, int(s))
}
func newDynamic(params map[string]interface{}) (Provider, error) {
	p := map[string]interface{}{}
	for k, v := range params {
		if k != "library" {
			p[k] = v
		}
	}
	b, e := json.Marshal(p)
	if e != nil {
		return nil, ErrInvalidArgument
	}
	data := C.CBytes(b)
	defer C.free(data)
	lib := C.CString(params["library"].(string))
	defer C.free(unsafe.Pointer(lib))
	var status C.int
	n := C.native_open(lib, data, C.size_t(len(b)), &status)
	if n == nil {
		if e := nativeError(status); e != nil {
			return nil, e
		}
		return nil, ErrInvalidData
	}
	return &dynamicProvider{n}, nil
}
func (p *dynamicProvider) Get(c context.Context, k string) (Value, error) {
	return p.get(c, k, 0)
}
func (p *dynamicProvider) getNonEmpty(c context.Context, k string, maxBytes int) (Value, error) {
	return p.get(c, k, maxBytes)
}
func (p *dynamicProvider) get(c context.Context, k string, maxBytes int) (Value, error) {
	if e := c.Err(); e != nil {
		return Value{}, e
	}
	key := C.CBytes([]byte(k))
	defer C.free(key)
	r := C.native_get(p.native, key, C.size_t(len(k)))
	defer C.native_release(r.value)
	if e := nativeError(r.status); e != nil {
		return Value{}, e
	}
	if maxBytes > 0 && (r.value.len == 0 || r.value.len > C.size_t(maxBytes)) {
		return Value{}, nil
	}
	return Value{C.GoBytes(unsafe.Pointer(r.value.data), C.int(r.value.len)), r.found != 0}, nil
}
func (p *dynamicProvider) Set(c context.Context, k string, v []byte, t time.Duration) error {
	if e := c.Err(); e != nil {
		return e
	}
	key := C.CBytes([]byte(k))
	defer C.free(key)
	data := C.CBytes(v)
	defer C.free(data)
	ttl := int64(-1)
	if t > 0 {
		ttl = int64(t / time.Millisecond)
		if t%time.Millisecond != 0 {
			ttl++
		}
	}
	return nativeError(C.native_set(p.native, key, C.size_t(len(k)), data, C.size_t(len(v)), C.int64_t(ttl)).status)
}
func (p *dynamicProvider) Delete(c context.Context, keys []string) (uint64, error) {
	if len(keys) == 0 {
		return 0, nil
	}
	if err := c.Err(); err != nil {
		return 0, err
	}
	// Elements point only to C-owned bytes and are borrowed for this call.
	nativeKeys := make([]C.OvCacheByteSliceV1, len(keys))
	defer func() {
		for _, key := range nativeKeys {
			C.free(unsafe.Pointer(key.data))
		}
	}()
	for i, key := range keys {
		if key != "" {
			nativeKeys[i].data = (*C.uint8_t)(C.CBytes([]byte(key)))
			nativeKeys[i].len = C.size_t(len(key))
		}
	}
	if err := c.Err(); err != nil {
		return 0, err
	}
	result := C.native_delete(p.native, &nativeKeys[0], C.size_t(len(nativeKeys)))
	if err := nativeError(result.status); err != nil {
		return 0, err
	}
	return uint64(result.count), nil
}
func (p *dynamicProvider) Ping(c context.Context) error {
	if e := c.Err(); e != nil {
		return e
	}
	return nativeError(C.native_ping(p.native))
}
func (p *dynamicProvider) Close() error { return nativeError(C.native_close(p.native)) }

func (p *dynamicProvider) ExecuteProgram(ctx context.Context, program Program) ([]byte, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	var allocations []unsafe.Pointer
	defer func() {
		for _, ptr := range allocations {
			C.free(ptr)
		}
	}()
	slice := func(value string) C.OvCacheByteSliceV1 {
		ptr := C.CBytes([]byte(value))
		allocations = append(allocations, ptr)
		return C.OvCacheByteSliceV1{data: (*C.uint8_t)(ptr), len: C.size_t(len(value))}
	}
	id := slice(program.ID)
	// Keep the v1 ABI layout, but choose implementations exclusively by ID.
	var source C.OvCacheByteSliceV1
	keys := make([]C.OvCacheByteSliceV1, len(program.Keys))
	args := make([]C.OvCacheByteSliceV1, len(program.Args))
	for i, value := range program.Keys {
		keys[i] = slice(value)
	}
	for i, value := range program.Args {
		args[i] = slice(value)
	}
	var kp, ap *C.OvCacheByteSliceV1
	if len(keys) > 0 {
		kp = &keys[0]
	}
	if len(args) > 0 {
		ap = &args[0]
	}
	result := C.native_program(p.native, id, source, kp, C.size_t(len(keys)), ap, C.size_t(len(args)))
	defer C.native_release(result.value)
	if err := nativeError(result.status); err != nil {
		return nil, err
	}
	return C.GoBytes(unsafe.Pointer(result.value.data), C.int(result.value.len)), nil
}
