//go:build !linux

package localfs

import "os"

func fileIdentity(os.FileInfo) string {
	return ""
}
