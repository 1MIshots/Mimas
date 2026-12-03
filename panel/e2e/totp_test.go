package e2e

import (
	"crypto/hmac"
	"crypto/sha1"
	"encoding/base32"
	"encoding/binary"
	"fmt"
	"testing"
	"time"
)

// phone is the administrator's authenticator in an end-to-end test: it
// keeps the key the panel showed once and gives each code once. The real
// binary uses the database clock, so when two codes of one step are used it
// takes the next step (accepted, ADR-0023 п.6) or waits for it.
type phone struct {
	key  string
	last int64
}

func (p *phone) code(t *testing.T) string {
	t.Helper()
	for {
		now := time.Now().Unix() / 30
		step := now
		if step <= p.last {
			step = p.last + 1
		}
		if step <= now+1 {
			p.last = step
			return totpCode(t, p.key, step)
		}
		time.Sleep(time.Until(time.Unix((p.last)*30, 0)) + 200*time.Millisecond)
	}
}

func totpCode(t *testing.T, key string, step int64) string {
	t.Helper()
	seed, err := base32.StdEncoding.WithPadding(base32.NoPadding).DecodeString(key)
	if err != nil {
		t.Fatal(err)
	}
	var counter [8]byte
	binary.BigEndian.PutUint64(counter[:], uint64(step))
	mac := hmac.New(sha1.New, seed)
	mac.Write(counter[:])
	sum := mac.Sum(nil)
	o := sum[19] & 0x0f
	return fmt.Sprintf("%06d", (binary.BigEndian.Uint32(sum[o:o+4])&0x7fffffff)%1000000)
}

// login logs in with the password and TOTP and returns a full session. The
// first login of an account enables TOTP (mandatory, ADR-0023 В3-а): the
// phone keeps the key.
func (c client) login(username, password string, p *phone) string {
	c.t.Helper()
	step := c.must(201, "POST", "/api/v1/sessions", "", map[string]string{"username": username, "password": password})
	token := step["token"].(string)
	switch step["stage"] {
	case "enrollment":
		p.key = c.must(201, "POST", "/api/v1/me/totp/enrollment", token, nil)["secret"].(string)
		return c.must(201, "POST", "/api/v1/me/totp/enrollment/confirm", token, map[string]string{"code": p.code(c.t)})["token"].(string)
	case "second_factor":
		return c.must(201, "POST", "/api/v1/sessions/current/second-factor", token, map[string]string{"code": p.code(c.t)})["token"].(string)
	}
	c.t.Fatalf("login stage: %v", step)
	return ""
}
