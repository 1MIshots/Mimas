// mimas-release creates and signs Mimas Node release manifests (A0-04).
//
//	mimas-release keygen -key release.key
//	    Creates an Ed25519 signing key (0600) and prints the public key that the
//	    panel shows next to the install command (--trusted-key).
//	mimas-release sign -key release.key -version 0.1.0 -out dist \
//	    -artifact linux-amd64=./mimas-node-amd64 [-artifact linux-arm64=...]
//	    Writes dist/manifest, dist/manifest.sig and the artifacts.
//
// Keep the key offline. Whoever holds it can ship code to every node.
package main

import (
	"crypto/ed25519"
	"crypto/rand"
	"crypto/sha256"
	"crypto/x509"
	"encoding/base64"
	"encoding/hex"
	"encoding/pem"
	"errors"
	"flag"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
)

var (
	versionRE = regexp.MustCompile(`^[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.]+)?$`)
	archs     = map[string]bool{"linux-amd64": true, "linux-arm64": true}
)

// keygen writes a new PKCS#8 Ed25519 key and returns the base64 SPKI public key.
func keygen(path string) (string, error) {
	pub, priv, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		return "", err
	}
	der, err := x509.MarshalPKCS8PrivateKey(priv)
	if err != nil {
		return "", err
	}
	f, err := os.OpenFile(path, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0o600) // never overwrite a key
	if err != nil {
		return "", err
	}
	defer f.Close()
	if err := pem.Encode(f, &pem.Block{Type: "PRIVATE KEY", Bytes: der}); err != nil {
		return "", err
	}
	return publicKey(pub)
}

func publicKey(pub ed25519.PublicKey) (string, error) {
	der, err := x509.MarshalPKIXPublicKey(pub)
	if err != nil {
		return "", err
	}
	return base64.StdEncoding.EncodeToString(der), nil
}

func loadKey(path string) (ed25519.PrivateKey, error) {
	b, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	blk, _ := pem.Decode(b)
	if blk == nil || blk.Type != "PRIVATE KEY" {
		return nil, errors.New("not a PEM private key")
	}
	k, err := x509.ParsePKCS8PrivateKey(blk.Bytes)
	if err != nil {
		return nil, err
	}
	priv, ok := k.(ed25519.PrivateKey)
	if !ok {
		return nil, errors.New("not an Ed25519 key")
	}
	return priv, nil
}

// sign writes the manifest, its detached signature and the artifacts to out.
func sign(keyPath, version string, artifacts map[string]string, out string) error {
	if !versionRE.MatchString(version) {
		return fmt.Errorf("invalid version %q (want MAJOR.MINOR.PATCH[-suffix])", version)
	}
	if len(artifacts) == 0 {
		return errors.New("no artifacts")
	}
	priv, err := loadKey(keyPath)
	if err != nil {
		return err
	}
	if err := os.MkdirAll(out, 0o755); err != nil {
		return err
	}
	var keys []string
	for a := range artifacts {
		if !archs[a] {
			return fmt.Errorf("unsupported arch %q", a)
		}
		keys = append(keys, a)
	}
	sort.Strings(keys)
	var m strings.Builder
	fmt.Fprintf(&m, "mimas-manifest v1\nproduct mimas-node\nversion %s\nchannel stable\n", version)
	for _, a := range keys {
		name := fmt.Sprintf("mimas-node-%s-%s", version, a)
		sum, err := copyHash(artifacts[a], filepath.Join(out, name))
		if err != nil {
			return err
		}
		fmt.Fprintf(&m, "artifact %s %s %s\n", a, sum, name)
	}
	manifest := []byte(m.String())
	if err := os.WriteFile(filepath.Join(out, "manifest"), manifest, 0o644); err != nil {
		return err
	}
	return os.WriteFile(filepath.Join(out, "manifest.sig"), ed25519.Sign(priv, manifest), 0o644)
}

func copyHash(src, dst string) (string, error) {
	in, err := os.Open(src)
	if err != nil {
		return "", err
	}
	defer in.Close()
	outF, err := os.OpenFile(dst, os.O_WRONLY|os.O_CREATE|os.O_TRUNC, 0o644)
	if err != nil {
		return "", err
	}
	defer outF.Close()
	h := sha256.New()
	if _, err := io.Copy(io.MultiWriter(outF, h), in); err != nil {
		return "", err
	}
	return hex.EncodeToString(h.Sum(nil)), nil
}

type artifactFlags map[string]string

func (a artifactFlags) String() string { return "" }
func (a artifactFlags) Set(v string) error {
	arch, path, ok := strings.Cut(v, "=")
	if !ok {
		return errors.New("want ARCH=PATH")
	}
	a[arch] = path
	return nil
}

func main() {
	if len(os.Args) < 2 {
		fmt.Fprintln(os.Stderr, "usage: mimas-release keygen|sign [flags]")
		os.Exit(2)
	}
	fs := flag.NewFlagSet(os.Args[1], flag.ExitOnError)
	key := fs.String("key", "release.key", "private key file")
	var err error
	switch os.Args[1] {
	case "keygen":
		fs.Parse(os.Args[2:])
		var pub string
		if pub, err = keygen(*key); err == nil {
			fmt.Printf("public key (--trusted-key): %s\n", pub)
		}
	case "sign":
		version := fs.String("version", "", "release version")
		out := fs.String("out", "dist", "output directory")
		arts := artifactFlags{}
		fs.Var(arts, "artifact", "ARCH=PATH (repeatable)")
		fs.Parse(os.Args[2:])
		if err = sign(*key, *version, arts, *out); err == nil {
			fmt.Printf("signed mimas-node %s → %s\n", *version, *out)
		}
	default:
		err = fmt.Errorf("unknown command %q", os.Args[1])
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, "mimas-release:", err)
		os.Exit(1)
	}
}
