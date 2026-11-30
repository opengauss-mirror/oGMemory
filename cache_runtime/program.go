package cacheruntime

import (
	"context"
	"fmt"
)

// Program selects a versioned atomic operation by ID. Providers own the
// implementation; consumers own keys, arguments and the result schema.
// It is optional: KV-only providers remain valid CacheFS backends.
type Program struct {
	ID         string
	Keys, Args []string
}
type ProgramProvider interface {
	ExecuteProgram(context.Context, Program) ([]byte, error)
}

func ExecuteProgram(ctx context.Context, r Runtime, p Program) ([]byte, error) {
	executor, ok := r.(ProgramProvider)
	if !ok {
		return nil, ErrUnsupported
	}
	return executor.ExecuteProgram(ctx, p)
}
func (r *managed) ExecuteProgram(ctx context.Context, p Program) ([]byte, error) {
	if p.ID == "" || len(p.Keys) > 256 || len(p.Args) > 256 {
		return nil, ErrInvalidArgument
	}
	p.Keys = append([]string(nil), p.Keys...)
	p.Args = append([]string(nil), p.Args...)
	executor, ok := r.p.(ProgramProvider)
	if !ok {
		return nil, fmt.Errorf("%w: atomic program %s", ErrUnsupported, p.ID)
	}
	return call(r, ctx, func(c context.Context) ([]byte, error) { return executor.ExecuteProgram(c, p) })
}

func CheckCoordination(ctx context.Context, r Runtime) error {
	m, ok := r.(*managed)
	if !ok {
		return ErrUnsupported
	}
	if p, ok := m.p.(interface{ CheckCoordination(context.Context) error }); ok {
		_, err := call(m, ctx, func(c context.Context) (struct{}, error) { return struct{}{}, p.CheckCoordination(c) })
		return err
	}
	// Dynamic programs must attest the same coordination contract in their probe.
	return nil
}
