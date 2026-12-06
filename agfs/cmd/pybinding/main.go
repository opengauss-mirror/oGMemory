package main

/*
#include <stdlib.h>
#include <stdint.h>
*/
import "C"

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"github.com/c4pt0r/agfs/agfs-server/pkg/config"
	"github.com/ogmemory/cache-runtime/pathlock"
	"io/fs"
	"path"
	"regexp"
	"sync"
	"sync/atomic"
	"time"
	"unsafe"

	"github.com/c4pt0r/agfs/agfs-server/pkg/filesystem"
	"github.com/c4pt0r/agfs/agfs-server/pkg/mountablefs"
	"github.com/c4pt0r/agfs/agfs-server/pkg/plugin"
	"github.com/c4pt0r/agfs/agfs-server/pkg/plugin/api"
	"github.com/c4pt0r/agfs/agfs-server/pkg/plugin/loader"
	"github.com/c4pt0r/agfs/agfs-server/pkg/plugins/gptfs"
	"github.com/c4pt0r/agfs/agfs-server/pkg/plugins/heartbeatfs"
	"github.com/c4pt0r/agfs/agfs-server/pkg/plugins/hellofs"
	"github.com/c4pt0r/agfs/agfs-server/pkg/plugins/httpfs"
	"github.com/c4pt0r/agfs/agfs-server/pkg/plugins/kvfs"
	"github.com/c4pt0r/agfs/agfs-server/pkg/plugins/localfs"
	"github.com/c4pt0r/agfs/agfs-server/pkg/plugins/memfs"
	"github.com/c4pt0r/agfs/agfs-server/pkg/plugins/queuefs"
	"github.com/c4pt0r/agfs/agfs-server/pkg/plugins/s3fs"
	"github.com/c4pt0r/agfs/agfs-server/pkg/plugins/serverinfofs"
	"github.com/c4pt0r/agfs/agfs-server/pkg/plugins/sqlfs"
	"github.com/c4pt0r/agfs/agfs-server/pkg/plugins/streamfs"
	"github.com/c4pt0r/agfs/agfs-server/pkg/plugins/streamrotatefs"
	log "github.com/sirupsen/logrus"
)

var (
	globalFS          *mountablefs.MountableFS
	globalFSMu        sync.RWMutex
	registrationLocks sync.Map
	registrationID    atomic.Int64
	handleMap         = make(map[int64]filesystem.FileHandle)
	handleMapMu       sync.RWMutex
	handleIDGen       int64
	errorBuffer       = make(map[int64]nativeErrorInfo)
	errorBufferMu     sync.RWMutex
	errorIDGen        int64
)

func init() {
	poolConfig := api.PoolConfig{
		MaxInstances: 10,
	}
	globalFS = mountablefs.NewMountableFS(poolConfig)
	registerBuiltinPlugins()
}

func registerBuiltinPlugins() {
	registerFunc := func(name string, factory func() plugin.ServicePlugin) {
		globalFS.RegisterPluginFactory(name, factory)
	}

	registerFunc("serverinfofs", func() plugin.ServicePlugin { return serverinfofs.NewServerInfoFSPlugin() })
	registerFunc("memfs", func() plugin.ServicePlugin { return memfs.NewMemFSPlugin() })
	registerFunc("queuefs", func() plugin.ServicePlugin { return queuefs.NewQueueFSPlugin() })
	registerFunc("kvfs", func() plugin.ServicePlugin { return kvfs.NewKVFSPlugin() })
	registerFunc("hellofs", func() plugin.ServicePlugin { return hellofs.NewHelloFSPlugin() })
	registerFunc("heartbeatfs", func() plugin.ServicePlugin { return heartbeatfs.NewHeartbeatFSPlugin() })
	registerFunc("httpfs", func() plugin.ServicePlugin { return httpfs.NewHTTPFSPlugin() })
	registerFunc("s3fs", func() plugin.ServicePlugin { return s3fs.NewS3FSPlugin() })
	registerFunc("streamfs", func() plugin.ServicePlugin { return streamfs.NewStreamFSPlugin() })
	registerFunc("streamrotatefs", func() plugin.ServicePlugin { return streamrotatefs.NewStreamRotateFSPlugin() })
	registerFunc("sqlfs", func() plugin.ServicePlugin { return sqlfs.NewSQLFSPlugin() })
	registerFunc("localfs", func() plugin.ServicePlugin { return localfs.NewLocalFSPlugin() })
	registerFunc("gptfs", func() plugin.ServicePlugin { return gptfs.NewGptfs() })
}

type nativeErrorInfo struct {
	message string
	status  C.int
}

func storeError(err error) int64 {
	if err == nil {
		return 0
	}
	info := nativeErrorInfo{message: err.Error(), status: nativeErrorStatus(err)}
	errorBufferMu.Lock()
	errorIDGen++
	id := errorIDGen
	errorBuffer[id] = info
	errorBufferMu.Unlock()
	return id
}

func takeError(id int64) nativeErrorInfo {
	errorBufferMu.Lock()
	info := errorBuffer[id]
	delete(errorBuffer, id)
	errorBufferMu.Unlock()
	return info
}

func nativeErrorStatus(err error) C.int {
	switch {
	case errors.Is(err, filesystem.ErrNotFound), errors.Is(err, fs.ErrNotExist):
		return 404
	case errors.Is(err, filesystem.ErrAlreadyExists), errors.Is(err, fs.ErrExist):
		return 409
	case errors.Is(err, filesystem.ErrPermissionDenied), errors.Is(err, fs.ErrPermission):
		return 403
	default:
		return 0
	}
}

func storeHandle(handle filesystem.FileHandle) int64 {
	handleMapMu.Lock()
	handleIDGen++
	id := handleIDGen
	handleMap[id] = handle
	handleMapMu.Unlock()
	return id
}

func getHandle(id int64) filesystem.FileHandle {
	handleMapMu.RLock()
	handle := handleMap[id]
	handleMapMu.RUnlock()
	return handle
}

func removeHandle(id int64) {
	handleMapMu.Lock()
	delete(handleMap, id)
	handleMapMu.Unlock()
}

//export AGFS_LockRegistration
func AGFS_LockRegistration(clientID int64, path *C.char) *C.char {
	globalFSMu.RLock()
	fs := globalFS
	globalFSMu.RUnlock()
	locked, err := fs.LockRegistration(C.GoString(path))
	if err == mountablefs.ErrRegistrationUnsupported {
		return C.CString(`{"supported":false}`)
	}
	if err != nil {
		return C.CString(fmt.Sprintf(`{"error_id":%d}`, storeError(err)))
	}
	id := -registrationID.Add(1)
	registrationLocks.Store(id, locked)
	return C.CString(fmt.Sprintf(`{"supported":true,"id":%d}`, id))
}

//export AGFS_UnlockRegistration
func AGFS_UnlockRegistration(id int64) {
	if release, ok := registrationLocks.LoadAndDelete(id); ok {
		release.(*mountablefs.Registration).Close()
	}
}

func clientFilesystem(id int64) (*mountablefs.MountableFS, func(), error) {
	if id < 0 {
		if value, ok := registrationLocks.Load(id); ok {
			lock := value.(*mountablefs.Registration)
			if done, open := lock.Enter(); open {
				return lock.FS, done, nil
			}
		}
		return nil, nil, fmt.Errorf("registration session closed")
	}
	globalFSMu.RLock()
	defer globalFSMu.RUnlock()
	return globalFS, func() {}, nil
}

//export AGFS_NewClient
func AGFS_NewClient() int64 {
	return 1
}

//export AGFS_FreeClient
func AGFS_FreeClient(clientID int64) {
}

//export AGFS_GetLastError
func AGFS_GetLastError(errorID int64) *C.char {
	return AGFS_GetLastErrorWithStatus(errorID, nil)
}

//export AGFS_GetLastErrorWithStatus
func AGFS_GetLastErrorWithStatus(errorID int64, status *C.int) *C.char {
	info := takeError(errorID)
	if status != nil {
		*status = info.status
	}
	return C.CString(info.message)
}

//export AGFS_FreeString
func AGFS_FreeString(s *C.char) {
	C.free(unsafe.Pointer(s))
}

//export AGFS_Health
func AGFS_Health(clientID int64) C.int {
	return C.int(1)
}

//export AGFS_GetCapabilities
func AGFS_GetCapabilities(clientID int64) *C.char {
	caps := map[string]interface{}{
		"version":  "binding",
		"features": []string{"handlefs", "grep", "digest", "stream", "touch"},
	}
	data, _ := json.Marshal(caps)
	return C.CString(string(data))
}

//export AGFS_Ls
func AGFS_Ls(clientID int64, path *C.char) *C.char {
	return listDirectory(clientID, path, false)
}

//export AGFS_LsFresh
func AGFS_LsFresh(clientID int64, path *C.char) *C.char {
	return listDirectory(clientID, path, true)
}

func listDirectory(clientID int64, path *C.char, fresh bool) *C.char {
	p := C.GoString(path)
	fs, done, sessionErr := clientFilesystem(clientID)
	if sessionErr != nil {
		return C.CString(fmt.Sprintf(`{"error_id":%d}`, storeError(sessionErr)))
	}
	defer done()

	readDir := fs.ReadDir
	if fresh {
		readDir = fs.ReadDirFresh
	}
	files, err := readDir(p)
	if err != nil {
		errorID := storeError(err)
		return C.CString(fmt.Sprintf(`{"error_id": %d}`, errorID))
	}

	result := make([]map[string]interface{}, len(files))
	for i, f := range files {
		result[i] = map[string]interface{}{
			"name":    f.Name,
			"size":    f.Size,
			"mode":    f.Mode,
			"modTime": f.ModTime.Format(time.RFC3339Nano),
			"isDir":   f.IsDir,
		}
	}

	data, _ := json.Marshal(map[string]interface{}{"files": result})
	return C.CString(string(data))
}

//export AGFS_Read
func AGFS_Read(clientID int64, path *C.char, offset C.int64_t, size C.int64_t, outData **C.char, outSize *C.int64_t) C.int64_t {
	p := C.GoString(path)
	fs, done, sessionErr := clientFilesystem(clientID)
	if sessionErr != nil {
		return C.int64_t(storeError(sessionErr))
	}
	defer done()

	data, err := fs.Read(p, int64(offset), int64(size))
	if err != nil && err.Error() != "EOF" {
		errorID := storeError(err)
		return C.int64_t(errorID)
	}

	if len(data) > 0 {
		*outData = (*C.char)(C.CBytes(data))
		*outSize = C.int64_t(len(data))
	} else {
		*outData = nil
		*outSize = 0
	}
	return 0
}

//export AGFS_Write
func AGFS_Write(clientID int64, path *C.char, data unsafe.Pointer, dataSize C.int64_t) *C.char {
	p := C.GoString(path)
	bytesData := C.GoBytes(data, C.int(dataSize))

	fs, done, sessionErr := clientFilesystem(clientID)
	if sessionErr != nil {
		return C.CString(fmt.Sprintf(`{"error_id":%d}`, storeError(sessionErr)))
	}
	defer done()

	n, err := fs.Write(p, bytesData, -1, filesystem.WriteFlagCreate|filesystem.WriteFlagTruncate)
	if err != nil {
		errorID := storeError(err)
		return C.CString(fmt.Sprintf(`{"error_id": %d}`, errorID))
	}

	return C.CString(fmt.Sprintf(`{"message": "Written %d bytes"}`, n))
}

const maxWriteChunkSize int64 = 1024 * 1024

//export AGFS_MaxWriteChunkSize
func AGFS_MaxWriteChunkSize() C.int64_t { return C.int64_t(maxWriteChunkSize) }

//export AGFS_WriteChunk
func AGFS_WriteChunk(clientID int64, path *C.char, data unsafe.Pointer, dataSize C.int64_t, offset C.int64_t, truncate C.int) *C.char {
	if dataSize < 0 || dataSize > C.int64_t(maxWriteChunkSize) || offset < 0 {
		return C.CString(fmt.Sprintf(`{"error_id": %d}`, storeError(fmt.Errorf("invalid write chunk bounds"))))
	}
	fs, done, sessionErr := clientFilesystem(clientID)
	if sessionErr != nil {
		return C.CString(fmt.Sprintf(`{"error_id": %d}`, storeError(sessionErr)))
	}
	defer done()
	flags := filesystem.WriteFlagCreate | filesystem.WriteFlagSync
	if truncate != 0 {
		flags |= filesystem.WriteFlagTruncate
	}
	n, err := fs.Write(C.GoString(path), C.GoBytes(data, C.int(dataSize)), int64(offset), flags)
	if err != nil {
		return C.CString(fmt.Sprintf(`{"error_id": %d}`, storeError(err)))
	}
	return C.CString(fmt.Sprintf(`{"bytes_written": %d}`, n))
}

//export AGFS_Create
func AGFS_Create(clientID int64, path *C.char) *C.char {
	p := C.GoString(path)

	fs, done, sessionErr := clientFilesystem(clientID)
	if sessionErr != nil {
		return C.CString(fmt.Sprintf(`{"error_id":%d}`, storeError(sessionErr)))
	}
	defer done()

	err := fs.Create(p)
	if err != nil {
		errorID := storeError(err)
		return C.CString(fmt.Sprintf(`{"error_id": %d}`, errorID))
	}

	return C.CString(`{"message": "file created"}`)
}

//export AGFS_Mkdir
func AGFS_Mkdir(clientID int64, path *C.char, mode C.uint) *C.char {
	p := C.GoString(path)

	fs, done, sessionErr := clientFilesystem(clientID)
	if sessionErr != nil {
		return C.CString(fmt.Sprintf(`{"error_id":%d}`, storeError(sessionErr)))
	}
	defer done()

	err := fs.Mkdir(p, uint32(mode))
	if err != nil {
		errorID := storeError(err)
		return C.CString(fmt.Sprintf(`{"error_id": %d}`, errorID))
	}

	return C.CString(`{"message": "directory created"}`)
}

//export AGFS_Rm
func AGFS_Rm(clientID int64, path *C.char, recursive C.int) *C.char {
	p := C.GoString(path)

	fs, done, sessionErr := clientFilesystem(clientID)
	if sessionErr != nil {
		return C.CString(fmt.Sprintf(`{"error_id":%d}`, storeError(sessionErr)))
	}
	defer done()

	var err error
	if recursive != 0 {
		err = fs.RemoveAll(p)
	} else {
		err = fs.Remove(p)
	}

	if err != nil {
		errorID := storeError(err)
		return C.CString(fmt.Sprintf(`{"error_id": %d}`, errorID))
	}

	return C.CString(`{"message": "deleted"}`)
}

//export AGFS_Stat
func AGFS_Stat(clientID int64, path *C.char) *C.char {
	p := C.GoString(path)

	fs, done, sessionErr := clientFilesystem(clientID)
	if sessionErr != nil {
		return C.CString(fmt.Sprintf(`{"error_id":%d}`, storeError(sessionErr)))
	}
	defer done()

	info, err := fs.Stat(p)
	if err != nil {
		errorID := storeError(err)
		return C.CString(fmt.Sprintf(`{"error_id": %d}`, errorID))
	}

	result := map[string]interface{}{
		"name":    info.Name,
		"size":    info.Size,
		"mode":    info.Mode,
		"modTime": info.ModTime.Format(time.RFC3339Nano),
		"isDir":   info.IsDir,
		"meta":    info.Meta,
	}

	data, _ := json.Marshal(result)
	return C.CString(string(data))
}

//export AGFS_Mv
func AGFS_Mv(clientID int64, oldPath *C.char, newPath *C.char) *C.char {
	oldP := C.GoString(oldPath)
	newP := C.GoString(newPath)

	fs, done, sessionErr := clientFilesystem(clientID)
	if sessionErr != nil {
		return C.CString(fmt.Sprintf(`{"error_id":%d}`, storeError(sessionErr)))
	}
	defer done()

	err := fs.Rename(oldP, newP)
	if err != nil {
		errorID := storeError(err)
		return C.CString(fmt.Sprintf(`{"error_id": %d}`, errorID))
	}

	return C.CString(`{"message": "renamed"}`)
}

//export AGFS_Chmod
func AGFS_Chmod(clientID int64, path *C.char, mode C.uint) *C.char {
	p := C.GoString(path)

	fs, done, sessionErr := clientFilesystem(clientID)
	if sessionErr != nil {
		return C.CString(fmt.Sprintf(`{"error_id":%d}`, storeError(sessionErr)))
	}
	defer done()

	err := fs.Chmod(p, uint32(mode))
	if err != nil {
		errorID := storeError(err)
		return C.CString(fmt.Sprintf(`{"error_id": %d}`, errorID))
	}

	return C.CString(`{"message": "permissions changed"}`)
}

//export AGFS_Touch
func AGFS_Touch(clientID int64, path *C.char) *C.char {
	p := C.GoString(path)

	globalFSMu.RLock()
	fs := globalFS
	globalFSMu.RUnlock()

	err := fs.Touch(p)
	if err != nil {
		errorID := storeError(err)
		return C.CString(fmt.Sprintf(`{"error_id": %d}`, errorID))
	}

	return C.CString(`{"message": "touched"}`)
}

//export AGFS_Mounts
func AGFS_Mounts(clientID int64) *C.char {
	globalFSMu.RLock()
	fs := globalFS
	globalFSMu.RUnlock()

	mounts := fs.GetMounts()
	result := make([]map[string]interface{}, len(mounts))
	for i, m := range mounts {
		result[i] = map[string]interface{}{
			"path":   m.Path,
			"fstype": m.Plugin.Name(),
		}
	}

	data, _ := json.Marshal(map[string]interface{}{"mounts": result})
	return C.CString(string(data))
}

//export AGFS_Mount
func AGFS_Mount(clientID int64, fstype *C.char, path *C.char, configJSON *C.char) *C.char {
	fsType := C.GoString(fstype)
	p := C.GoString(path)
	cfgJSON := C.GoString(configJSON)

	var config map[string]interface{}
	if err := json.Unmarshal([]byte(cfgJSON), &config); err != nil {
		config = make(map[string]interface{})
	}

	globalFSMu.Lock()
	fs := globalFS
	globalFSMu.Unlock()

	err := fs.MountPlugin(fsType, p, config)
	if err != nil {
		errorID := storeError(err)
		return C.CString(fmt.Sprintf(`{"error_id": %d}`, errorID))
	}

	return C.CString(fmt.Sprintf(`{"message": "mounted %s at %s"}`, fsType, p))
}

//export AGFS_Unmount
func AGFS_Unmount(clientID int64, path *C.char) *C.char {
	p := C.GoString(path)

	globalFSMu.Lock()
	fs := globalFS
	globalFSMu.Unlock()

	err := fs.Unmount(p)
	if err != nil {
		errorID := storeError(err)
		return C.CString(fmt.Sprintf(`{"error_id": %d}`, errorID))
	}

	return C.CString(`{"message": "unmounted"}`)
}

//export AGFS_LoadPlugin
func AGFS_LoadPlugin(clientID int64, libraryPath *C.char) *C.char {
	libPath := C.GoString(libraryPath)

	globalFSMu.Lock()
	fs := globalFS
	globalFSMu.Unlock()

	p, err := fs.LoadExternalPlugin(libPath)
	if err != nil {
		errorID := storeError(err)
		return C.CString(fmt.Sprintf(`{"error_id": %d}`, errorID))
	}

	return C.CString(fmt.Sprintf(`{"message": "loaded plugin %s", "name": "%s"}`, libPath, p.Name()))
}

//export AGFS_UnloadPlugin
func AGFS_UnloadPlugin(clientID int64, libraryPath *C.char) *C.char {
	libPath := C.GoString(libraryPath)

	globalFSMu.Lock()
	fs := globalFS
	globalFSMu.Unlock()

	err := fs.UnloadExternalPlugin(libPath)
	if err != nil {
		errorID := storeError(err)
		return C.CString(fmt.Sprintf(`{"error_id": %d}`, errorID))
	}

	return C.CString(`{"message": "unloaded plugin"}`)
}

//export AGFS_ListPlugins
func AGFS_ListPlugins(clientID int64) *C.char {
	globalFSMu.RLock()
	fs := globalFS
	globalFSMu.RUnlock()

	plugins := fs.GetLoadedExternalPlugins()
	data, _ := json.Marshal(map[string]interface{}{"loaded_plugins": plugins})
	return C.CString(string(data))
}

//export AGFS_OpenHandle
func AGFS_OpenHandle(clientID int64, path *C.char, flags C.int, mode C.uint, lease C.int) C.int64_t {
	p := C.GoString(path)

	globalFSMu.RLock()
	fs := globalFS
	globalFSMu.RUnlock()

	handle, err := fs.OpenHandle(p, filesystem.OpenFlag(flags), uint32(mode))
	if err != nil {
		storeError(err)
		return -1
	}

	id := storeHandle(handle)
	return C.int64_t(id)
}

//export AGFS_CloseHandle
func AGFS_CloseHandle(handleID C.int64_t) *C.char {
	id := int64(handleID)
	handle := getHandle(id)
	if handle == nil {
		return C.CString(`{"error_id": 0}`)
	}

	err := handle.Close()
	removeHandle(id)

	if err != nil {
		errorID := storeError(err)
		return C.CString(fmt.Sprintf(`{"error_id": %d}`, errorID))
	}

	return C.CString(`{"message": "handle closed"}`)
}

//export AGFS_HandleRead
func AGFS_HandleRead(handleID C.int64_t, size C.int64_t, offset C.int64_t, hasOffset C.int) (*C.char, C.int64_t, C.int64_t) {
	id := int64(handleID)
	handle := getHandle(id)
	if handle == nil {
		errJSON := fmt.Sprintf(`{"error_id": %d}`, storeError(fmt.Errorf("handle %w", filesystem.ErrNotFound)))
		return C.CString(errJSON), 0, -1
	}

	buf := make([]byte, int(size))
	var n int
	var err error

	if hasOffset != 0 {
		n, err = handle.ReadAt(buf, int64(offset))
	} else {
		n, err = handle.Read(buf)
	}

	if err != nil && err.Error() != "EOF" {
		errJSON := fmt.Sprintf(`{"error_id": %d}`, storeError(err))
		return C.CString(errJSON), 0, -1
	}

	return C.CString(string(buf[:n])), C.int64_t(n), 0
}

//export AGFS_HandleWrite
func AGFS_HandleWrite(handleID C.int64_t, data unsafe.Pointer, dataSize C.int64_t, offset C.int64_t, hasOffset C.int) *C.char {
	id := int64(handleID)
	handle := getHandle(id)
	if handle == nil {
		return C.CString(fmt.Sprintf(`{"error_id": %d}`, storeError(fmt.Errorf("handle %w", filesystem.ErrNotFound))))
	}

	bytesData := C.GoBytes(data, C.int(dataSize))
	var n int
	var err error

	if hasOffset != 0 {
		n, err = handle.WriteAt(bytesData, int64(offset))
	} else {
		n, err = handle.Write(bytesData)
	}

	if err != nil {
		return C.CString(fmt.Sprintf(`{"error_id": %d}`, storeError(err)))
	}

	return C.CString(fmt.Sprintf(`{"bytes_written": %d}`, n))
}

//export AGFS_HandleSeek
func AGFS_HandleSeek(handleID C.int64_t, offset C.int64_t, whence C.int) *C.char {
	id := int64(handleID)
	handle := getHandle(id)
	if handle == nil {
		return C.CString(fmt.Sprintf(`{"error_id": %d}`, storeError(fmt.Errorf("handle %w", filesystem.ErrNotFound))))
	}

	newPos, err := handle.Seek(int64(offset), int(whence))
	if err != nil {
		return C.CString(fmt.Sprintf(`{"error_id": %d}`, storeError(err)))
	}

	return C.CString(fmt.Sprintf(`{"position": %d}`, newPos))
}

//export AGFS_HandleSync
func AGFS_HandleSync(handleID C.int64_t) *C.char {
	id := int64(handleID)
	handle := getHandle(id)
	if handle == nil {
		return C.CString(fmt.Sprintf(`{"error_id": %d}`, storeError(fmt.Errorf("handle %w", filesystem.ErrNotFound))))
	}

	err := handle.Sync()
	if err != nil {
		return C.CString(fmt.Sprintf(`{"error_id": %d}`, storeError(err)))
	}

	return C.CString(`{"message": "synced"}`)
}

//export AGFS_HandleStat
func AGFS_HandleStat(handleID C.int64_t) *C.char {
	id := int64(handleID)
	handle := getHandle(id)
	if handle == nil {
		return C.CString(fmt.Sprintf(`{"error_id": %d}`, storeError(fmt.Errorf("handle %w", filesystem.ErrNotFound))))
	}

	info, err := handle.Stat()
	if err != nil {
		return C.CString(fmt.Sprintf(`{"error_id": %d}`, storeError(err)))
	}

	result := map[string]interface{}{
		"name":    info.Name,
		"size":    info.Size,
		"mode":    info.Mode,
		"modTime": info.ModTime.Format(time.RFC3339Nano),
		"isDir":   info.IsDir,
	}

	data, _ := json.Marshal(result)
	return C.CString(string(data))
}

//export AGFS_ListHandles
func AGFS_ListHandles(clientID int64) *C.char {
	handleMapMu.RLock()
	handles := make([]map[string]interface{}, 0, len(handleMap))
	for id, h := range handleMap {
		handles = append(handles, map[string]interface{}{
			"handle_id": id,
			"path":      h.Path(),
		})
	}
	handleMapMu.RUnlock()

	data, _ := json.Marshal(map[string]interface{}{"handles": handles})
	return C.CString(string(data))
}

//export AGFS_GetHandleInfo
func AGFS_GetHandleInfo(handleID C.int64_t) *C.char {
	id := int64(handleID)
	handle := getHandle(id)
	if handle == nil {
		return C.CString(fmt.Sprintf(`{"error_id": %d}`, storeError(fmt.Errorf("handle %w", filesystem.ErrNotFound))))
	}

	result := map[string]interface{}{
		"handle_id": id,
		"path":      handle.Path(),
		"flags":     int(handle.Flags()),
	}

	data, _ := json.Marshal(result)
	return C.CString(string(data))
}

//export AGFS_GetPluginLoader
func AGFS_GetPluginLoader() unsafe.Pointer {
	globalFSMu.RLock()
	fs := globalFS
	globalFSMu.RUnlock()

	l := fs.GetPluginLoader()
	return unsafe.Pointer(l)
}

// GrepMatch represents a single match result
type GrepMatch struct {
	File    string `json:"file"`
	Line    int    `json:"line"`
	Content string `json:"content"`
}

// GrepResponse represents the grep search results
type GrepResponse struct {
	Matches []GrepMatch `json:"matches"`
	Count   int         `json:"count"`
}

func grepFile(fs *mountablefs.MountableFS, path string, re *regexp.Regexp, nodeLimit int) ([]GrepMatch, error) {
	data, err := fs.Read(path, 0, -1)
	if err != nil && err.Error() != "EOF" {
		return nil, err
	}

	var matches []GrepMatch
	scanner := bufio.NewScanner(bytes.NewReader(data))
	lineNum := 1

	for scanner.Scan() {
		if nodeLimit > 0 && len(matches) >= nodeLimit {
			break
		}
		line := scanner.Text()
		if re.MatchString(line) {
			matches = append(matches, GrepMatch{
				File:    path,
				Line:    lineNum,
				Content: line,
			})
		}
		lineNum++
	}

	if err := scanner.Err(); err != nil {
		return nil, err
	}

	return matches, nil
}

func grepDirectory(fs *mountablefs.MountableFS, dirPath string, re *regexp.Regexp, nodeLimit int) ([]GrepMatch, error) {
	var allMatches []GrepMatch

	entries, err := fs.ReadDir(dirPath)
	if err != nil {
		return nil, err
	}

	for _, entry := range entries {
		if nodeLimit > 0 && len(allMatches) >= nodeLimit {
			break
		}
		fullPath := path.Join(dirPath, entry.Name)

		if entry.IsDir {
			subMatches, err := grepDirectory(fs, fullPath, re, nodeLimit-len(allMatches))
			if err != nil {
				log.Warnf("failed to search directory %s: %v", fullPath, err)
				continue
			}
			allMatches = append(allMatches, subMatches...)
		} else {
			matches, err := grepFile(fs, fullPath, re, nodeLimit-len(allMatches))
			if err != nil {
				log.Warnf("failed to search file %s: %v", fullPath, err)
				continue
			}
			allMatches = append(allMatches, matches...)
		}
	}

	return allMatches, nil
}

//export AGFS_Grep
func AGFS_Grep(clientID int64, path *C.char, pattern *C.char, recursive C.int, caseInsensitive C.int, stream C.int, nodeLimit C.int) *C.char {
	p := C.GoString(path)
	pat := C.GoString(pattern)
	nodeLim := int(nodeLimit)

	globalFSMu.RLock()
	defer globalFSMu.RUnlock()
	fs := globalFS

	info, err := fs.Stat(p)
	if err != nil {
		errorID := storeError(err)
		return C.CString(fmt.Sprintf(`{"error_id": %d}`, errorID))
	}

	var re *regexp.Regexp
	if caseInsensitive != 0 {
		re, err = regexp.Compile("(?i)" + pat)
	} else {
		re, err = regexp.Compile(pat)
	}
	if err != nil {
		errorID := storeError(err)
		return C.CString(fmt.Sprintf(`{"error_id": %d}`, errorID))
	}

	var matches []GrepMatch
	if info.IsDir {
		if recursive == 0 {
			errorID := storeError(fmt.Errorf("path is a directory, use recursive=true to search"))
			return C.CString(fmt.Sprintf(`{"error_id": %d}`, errorID))
		}
		matches, err = grepDirectory(fs, p, re, nodeLim)
	} else {
		matches, err = grepFile(fs, p, re, nodeLim)
	}

	if err != nil {
		errorID := storeError(err)
		return C.CString(fmt.Sprintf(`{"error_id": %d}`, errorID))
	}

	response := GrepResponse{
		Matches: matches,
		Count:   len(matches),
	}

	data, _ := json.Marshal(response)
	return C.CString(string(data))
}

func GetMountableFS() *mountablefs.MountableFS {
	globalFSMu.RLock()
	defer globalFSMu.RUnlock()
	return globalFS
}

func SetMountableFS(fs *mountablefs.MountableFS) {
	globalFSMu.Lock()
	globalFS = fs
	globalFSMu.Unlock()
}

func GetPluginLoaderInternal() *loader.PluginLoader {
	return globalFS.GetPluginLoader()
}

func main() {}

//export AGFS_ConfigureCache
func AGFS_ConfigureCache(configJSON *C.char) *C.char {
	var cfg config.Config
	if err := json.Unmarshal([]byte(C.GoString(configJSON)), &cfg); err != nil {
		return C.CString(err.Error())
	}
	globalFSMu.Lock()
	defer globalFSMu.Unlock()
	if err := globalFS.ConfigureCacheConsumers(cfg.CacheFS, cfg.PathLock, cfg.Cache); err != nil {
		return C.CString(err.Error())
	}
	return nil
}

//export AGFS_Shutdown
func AGFS_Shutdown() *C.char {
	globalFSMu.Lock()
	defer globalFSMu.Unlock()
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if err := globalFS.Close(ctx); err != nil {
		return C.CString(err.Error())
	}
	return nil
}

//export AGFS_CacheStats
func AGFS_CacheStats() *C.char {
	globalFSMu.RLock()
	defer globalFSMu.RUnlock()
	data, _ := json.Marshal(globalFS.CacheStats())
	return C.CString(string(data))
}

//export AGFS_PathLock
func AGFS_PathLock(clientID C.int64_t, requestJSON *C.char) *C.char {
	request, err := pathlock.DecodeRequest(bytes.NewReader([]byte(C.GoString(requestJSON))))
	if err != nil {
		return C.CString(`{"error":"invalid pathlock request"}`)
	}
	result, err := globalFS.PathLock(context.Background(), request)
	if err != nil {
		return C.CString(`{"error":"pathlock failed; ownership is not confirmed"}`)
	}
	data, _ := json.Marshal(result)
	return C.CString(string(data))
}
