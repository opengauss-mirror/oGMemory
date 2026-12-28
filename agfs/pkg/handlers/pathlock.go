package handlers

import (
	"context"
	"encoding/json"
	"errors"
	cache "github.com/ogmemory/cache-runtime"
	"github.com/ogmemory/cache-runtime/pathlock"
	"net/http"
)

func (h *Handler) PathLock(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		writeError(w, http.StatusMethodNotAllowed, "Method not allowed")
		return
	}
	fs, ok := h.fs.(interface {
		PathLock(context.Context, pathlock.Request) (pathlock.Result, error)
	})
	if !ok {
		writeError(w, http.StatusNotImplemented, "cache pathlock unavailable")
		return
	}
	request, err := pathlock.DecodeRequest(r.Body)
	if err != nil {
		writeError(w, http.StatusBadRequest, "invalid pathlock request")
		return
	}
	result, err := fs.PathLock(r.Context(), request)
	if err != nil {
		status := http.StatusServiceUnavailable
		if errors.Is(err, cache.ErrUnsupported) {
			status = http.StatusNotImplemented
		}
		if errors.Is(err, cache.ErrInvalidArgument) {
			status = http.StatusBadRequest
		}
		// Mutations may have executed: clients must not interpret this as conflict.
		writeError(w, status, "pathlock failed; ownership is not confirmed")
		return
	}
	w.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(w).Encode(result)
}
