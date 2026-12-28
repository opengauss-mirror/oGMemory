package handlers

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/c4pt0r/agfs/agfs-server/pkg/filesystem"
	cache "github.com/ogmemory/cache-runtime"
	"github.com/ogmemory/cache-runtime/pathlock"
)

type pathlockFS struct {
	filesystem.FileSystem
	err   error
	calls int
}

func (f *pathlockFS) PathLock(context.Context, pathlock.Request) (pathlock.Result, error) {
	f.calls++
	return pathlock.Result{Contract: pathlock.Contract, Status: "ready", LeaseMS: 60000}, f.err
}
func TestPathLockErrorsFollowJSONContract(t *testing.T) {
	for _, tc := range []struct {
		name, method, body, message string
		err                         error
		unsupported                 bool
		status                      int
		calls                       int
	}{
		{name: "method", method: "GET", body: `{}`, message: "Method not allowed", status: 405},
		{name: "unavailable", method: "POST", body: `{}`, message: "cache pathlock unavailable", unsupported: true, status: 501},
		{name: "bad JSON", method: "POST", body: `{`, message: "invalid pathlock request", status: 400},
		{name: "unknown field", method: "POST", body: `{"surprise":true}`, message: "invalid pathlock request", status: 400},
		{name: "extra JSON", method: "POST", body: `{} {}`, message: "invalid pathlock request", status: 400},
		{name: "oversized", method: "POST", body: `{"path":"` + strings.Repeat("x", 17000) + `"}`, message: "invalid pathlock request", status: 400},
		{name: "invalid argument", method: "POST", body: `{}`, err: cache.ErrInvalidArgument, message: "pathlock failed; ownership is not confirmed", status: 400, calls: 1},
		{name: "unsupported operation", method: "POST", body: `{}`, err: cache.ErrUnsupported, message: "pathlock failed; ownership is not confirmed", status: 501, calls: 1},
		{name: "unknown result", method: "POST", body: `{}`, err: errors.New("response lost"), message: "pathlock failed; ownership is not confirmed", status: 503, calls: 1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			fs := &pathlockFS{err: tc.err}
			h := &Handler{fs: fs}
			if tc.unsupported {
				h.fs = nil
			}
			response := httptest.NewRecorder()
			h.PathLock(response, httptest.NewRequest(tc.method, "/api/v1/pathlocks", strings.NewReader(tc.body)))
			var body ErrorResponse
			if response.Code != tc.status || response.Header().Get("Content-Type") != "application/json" ||
				json.Unmarshal(response.Body.Bytes(), &body) != nil || body.Error != tc.message || fs.calls != tc.calls {
				t.Fatalf("code=%d content-type=%q body=%s calls=%d", response.Code, response.Header().Get("Content-Type"), response.Body, fs.calls)
			}
		})
	}
}
func TestPathLockSuccessRemainsJSON(t *testing.T) {
	h := &Handler{fs: &pathlockFS{}}
	response := httptest.NewRecorder()
	h.PathLock(response, httptest.NewRequest(http.MethodPost, "/api/v1/pathlocks", strings.NewReader(`{"op":"probe"}`)))
	var result pathlock.Result
	if response.Code != http.StatusOK || json.Unmarshal(response.Body.Bytes(), &result) != nil || result.Status != "ready" {
		t.Fatal(response.Code, response.Body.String())
	}
}
