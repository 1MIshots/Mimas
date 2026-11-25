// mimas-compile renders structural and runtime Xray JSON from spike fixtures,
// so the output can be checked by a real engine (`xray run -test -c runtime.json`)
// during A0-01. Test use only: secrets are read from a plain JSON file.
package main

import (
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"path/filepath"

	compiler "github.com/1mishots/mimas/spikes/a0-05-compiler"
)

func load(path string, v any) {
	b, err := os.ReadFile(path)
	if err != nil {
		fail(err)
	}
	if err := json.Unmarshal(b, v); err != nil {
		fail(fmt.Errorf("%s: %w", path, err))
	}
}

func fail(err error) {
	fmt.Fprintln(os.Stderr, "mimas-compile:", err)
	os.Exit(1)
}

func main() {
	specPath := flag.String("spec", "", "Mimas Spec JSON (required)")
	accessPath := flag.String("access", "", "Access State JSON")
	ovPath := flag.String("overrides", "", "override set JSON")
	secretsPath := flag.String("secrets", "", "TEST ONLY: JSON map of secret:// reference -> value (required)")
	outDir := flag.String("out", ".", "output directory")
	flag.Parse()
	if *specPath == "" || *secretsPath == "" {
		flag.Usage()
		os.Exit(2)
	}

	var spec compiler.Spec
	load(*specPath, &spec)
	sec := compiler.MapSecrets{}
	load(*secretsPath, &sec)
	var access *compiler.AccessState
	if *accessPath != "" {
		access = &compiler.AccessState{}
		load(*accessPath, access)
	}
	var ov *compiler.OverrideSet
	if *ovPath != "" {
		ov = &compiler.OverrideSet{}
		load(*ovPath, ov)
	}

	res, err := compiler.Compile(&spec, ov, access, sec)
	if err != nil {
		fail(err)
	}
	if err := os.MkdirAll(*outDir, 0o700); err != nil {
		fail(err)
	}
	if err := os.WriteFile(filepath.Join(*outDir, "structural.json"), res.Structural, 0o644); err != nil {
		fail(err)
	}
	// Runtime JSON contains secrets and credentials: owner-only permissions.
	if err := os.WriteFile(filepath.Join(*outDir, "runtime.json"), res.Runtime, 0o600); err != nil {
		fail(err)
	}
	fmt.Printf("structural %s\nruntime    %s\nrebased    %v\n", res.StructuralChecksum, res.RuntimeChecksum, res.Rebased)
}
