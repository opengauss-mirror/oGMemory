package pathlock

import (
	"bytes"
	"encoding/json"
	"io"

	cache "github.com/ogmemory/cache-runtime"
)

// DecodeRequest applies the same bounded, strict JSON contract to each transport.
func DecodeRequest(reader io.Reader) (Request, error) {
	var request Request
	body, err := io.ReadAll(io.LimitReader(reader, 16385))
	if err != nil {
		return request, err
	}
	if len(body) > 16384 {
		return request, cache.ErrInvalidArgument
	}
	decoder := json.NewDecoder(bytes.NewReader(body))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&request); err != nil {
		return Request{}, err
	}
	if err := decoder.Decode(new(interface{})); err != io.EOF {
		return Request{}, cache.ErrInvalidArgument
	}
	return request, nil
}
