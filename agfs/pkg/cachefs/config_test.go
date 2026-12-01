package cachefs

import (
	"encoding/json"
	"testing"

	"gopkg.in/yaml.v3"
)

func TestConfigRejectsUnsafePathsAndLimits(t *testing.T) {
	base := Config{Enabled: true, Namespace: "test", Mounts: []string{"/local"}}
	cases := []Config{
		{Enabled: true, Mounts: []string{"/local"}},
		{Enabled: true, Namespace: "test"},
		{Enabled: true, Namespace: "test", Mounts: []string{"/local", "/local/"}},
	}
	for _, p := range []string{"relative", "/local/../other", "/local\\other", "/local\x00"} {
		c := base
		c.BypassPrefixes = []string{p}
		cases = append(cases, c)
	}
	c := base
	c.MaxFileSizeBytes = 17 << 20
	cases = append(cases, c)
	c = base
	c.FileTTLSeconds = 1 << 60
	cases = append(cases, c)
	c = base
	c.TraversalMode = "unknown"
	cases = append(cases, c)
	for _, c := range cases {
		if e := c.Validate(); e == nil {
			t.Errorf("accepted %#v", c)
		}
	}
	if e := base.Validate(); e != nil {
		t.Fatal(e)
	}
	if e := (Config{}).Validate(); e != nil {
		t.Fatal("disabled config must remain compatible", e)
	}
}

func TestConfigObserveTimingOptIn(t *testing.T) {
	for _, tc := range []struct {
		name   string
		decode func(*Config) error
		want   bool
	}{
		{"default", func(*Config) error { return nil }, false},
		{"json", func(c *Config) error { return json.Unmarshal([]byte(`{"observe_timing":true}`), c) }, true},
		{"yaml", func(c *Config) error { return yaml.Unmarshal([]byte("observe_timing: true\n"), c) }, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var cfg Config
			if err := tc.decode(&cfg); err != nil {
				t.Fatal(err)
			}
			b, err := json.Marshal(cfg.Defaults())
			if err != nil {
				t.Fatal(err)
			}
			var got struct {
				ObserveTiming *bool `json:"observe_timing"`
			}
			if err := json.Unmarshal(b, &got); err != nil {
				t.Fatal(err)
			}
			if got.ObserveTiming == nil || *got.ObserveTiming != tc.want {
				t.Fatalf("observe_timing should be %t after defaults: %s", tc.want, b)
			}
		})
	}
}
