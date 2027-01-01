package backup

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"mime"
	"mime/multipart"
	"net/http"
	"net/url"
	"os"
	"reflect"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

const telegramTestToken = "123456:SYNTHETIC_TOKEN_ONLY"
const telegramTestChat int64 = 100123456

// No test in this file opens a listener or calls the network: all HTTP is
// terminated by this RoundTripper, while preserving the production URL checks.
type telegramTestTransport func(*http.Request) (*http.Response, error)

func (f telegramTestTransport) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

func telegramFixture() PreparedDelivery {
	data := []byte("synthetic-ciphertext-fixture\x00\xff\nnot-a-real-backup")
	sum := sha256.Sum256(data)
	return PreparedDelivery{metadata: DeliveryMetadata{
		Name:      "mimas-backup-v1-20261219T070000.000000000Z-AAAAAAAAAAAAAAAAAAAAAAAAAA.age",
		CreatedAt: time.Date(2026, 12, 19, 10, 0, 0, 0, time.FixedZone("fixture", 3*60*60)),
		Size:      int64(len(data)), SHA256: hex.EncodeToString(sum[:]), Mode: DeliveryArchive,
	}, ciphertext: data}
}
func telegramMetadataFixture() PreparedDelivery {
	p := telegramFixture()
	p.metadata.Mode = DeliveryMetadataOnly
	p.metadata.Size = DeliveryMaxBytes + 1
	p.ciphertext = nil
	return p
}
func telegramTestResponse(status int, body string) *http.Response {
	return &http.Response{StatusCode: status, Header: make(http.Header), Body: io.NopCloser(strings.NewReader(body))}
}
func telegramOK(id int64, typ string, message int64) *http.Response {
	return telegramTestResponse(http.StatusOK, fmt.Sprintf(`{"ok":true,"result":{"message_id":%d,"chat":{"id":%d,"type":%q}}}`, message, id, typ))
}
func telegramAssertURL(t *testing.T, r *http.Request, method string) {
	t.Helper()
	if r.GetBody != nil {
		t.Fatal("request can be replayed through GetBody")
	}
	if r.Method != http.MethodPost || r.URL.Scheme != "https" || r.URL.Host != "api.telegram.org" || r.URL.User != nil || r.URL.RawQuery != "" || r.URL.Fragment != "" || r.URL.Path != "/bot"+telegramTestToken+"/"+method {
		t.Fatal("request escaped the fixed HTTPS Bot API endpoint or used an unexpected method")
	}
}

type telegramCountReader struct {
	source io.Reader
	read   int64
}

func (r *telegramCountReader) Read(p []byte) (int, error) {
	n, err := r.source.Read(p)
	r.read += int64(n)
	return n, err
}
func telegramFields(t *testing.T, r *http.Request) (map[string]string, []byte, string) {
	t.Helper()
	if r.ContentLength <= 0 {
		t.Fatal("request omitted its bounded ContentLength")
	}
	counter := &telegramCountReader{source: r.Body}
	defer func() {
		if counter.read != r.ContentLength {
			t.Fatalf("read %d body bytes, ContentLength=%d", counter.read, r.ContentLength)
		}
	}()
	fields := make(map[string]string)
	media, params, err := mime.ParseMediaType(r.Header.Get("Content-Type"))
	if err != nil {
		t.Fatal(err)
	}
	var document []byte
	var filename string
	switch media {
	case "application/json":
		var v map[string]json.RawMessage
		if err := json.NewDecoder(counter).Decode(&v); err != nil {
			t.Fatal(err)
		}
		for k, b := range v {
			var s string
			if json.Unmarshal(b, &s) == nil {
				fields[k] = s
			} else {
				fields[k] = string(b)
			}
		}
	case "application/x-www-form-urlencoded":
		b, err := io.ReadAll(counter)
		if err != nil {
			t.Fatal(err)
		}
		v, err := url.ParseQuery(string(b))
		if err != nil {
			t.Fatal(err)
		}
		for k, values := range v {
			if len(values) != 1 {
				t.Fatal("duplicate form field")
			}
			fields[k] = values[0]
		}
	case "multipart/form-data":
		mr := multipart.NewReader(counter, params["boundary"])
		for {
			part, err := mr.NextPart()
			if err == io.EOF {
				break
			}
			if err != nil {
				t.Fatal(err)
			}
			b, err := io.ReadAll(part)
			if err != nil {
				t.Fatal(err)
			}
			if part.FormName() == "document" {
				if document != nil {
					t.Fatal("multiple documents")
				}
				document = b
				filename = part.FileName()
			} else {
				if _, ok := fields[part.FormName()]; ok {
					t.Fatal("duplicate multipart field")
				}
				fields[part.FormName()] = string(b)
			}
			part.Close()
		}
	default:
		t.Fatalf("unexpected content type %q", media)
	}
	return fields, document, filename
}
func telegramAssertSafeError(t *testing.T, err error) *TelegramError {
	t.Helper()
	if err == nil {
		t.Fatal("expected an error")
	}
	var te *TelegramError
	if !errors.As(err, &te) {
		t.Fatalf("expected safe TelegramError, got %T", err)
	}
	for _, s := range []string{err.Error(), fmt.Sprintf("%v", err), fmt.Sprintf("%+v", err), fmt.Sprintf("%#v", err)} {
		for _, secret := range []string{telegramTestToken, "SYNTHETIC_TOKEN_ONLY", "PRIVATE_RESPONSE_SENTINEL", "/srv/private-backup", "RAW_TRANSPORT_SENTINEL", "api.telegram.org/bot"} {
			if strings.Contains(s, secret) {
				t.Fatal("diagnostic included sensitive transport material")
			}
		}
	}
	if errors.Unwrap(err) != nil {
		t.Fatal("error wrapped an unsafe transport cause")
	}
	return te
}
func TestTelegramArchiveDeliveryUsesPreparedBytesAndNeutralMetadata(t *testing.T) {
	p := telegramFixture()
	original := append([]byte(nil), p.ciphertext...)
	calls := 0
	c, err := newTelegramClient(telegramTestToken, telegramTestChat, telegramTestTransport(func(r *http.Request) (*http.Response, error) {
		calls++
		if calls == 1 {
			telegramAssertURL(t, r, "sendMessage")
			fields, doc, _ := telegramFields(t, r)
			if fields["chat_id"] != fmt.Sprint(telegramTestChat) || len(fields) != 2 || fields["text"] == "" || doc != nil {
				t.Fatal("invalid harmless private-chat probe")
			}
			if strings.Contains(fields["text"], p.metadata.SHA256) || strings.Contains(fields["text"], p.metadata.Name) || strings.Contains(fields["text"], "synthetic-ciphertext") {
				t.Fatal("probe disclosed backup data")
			}
			return telegramOK(telegramTestChat, "private", 1), nil
		}
		if calls != 2 {
			t.Fatal("unexpected retry")
		}
		telegramAssertURL(t, r, "sendDocument")
		fields, document, filename := telegramFields(t, r)
		if fields["chat_id"] != fmt.Sprint(telegramTestChat) || len(fields) != 2 || filename != p.metadata.Name || !bytes.Equal(document, original) {
			t.Fatal("document was not the exact prepared snapshot")
		}
		sum := sha256.Sum256(document)
		if hex.EncodeToString(sum[:]) != p.metadata.SHA256 {
			t.Fatal("sent document checksum changed")
		}
		caption := fields["caption"]
		for _, required := range []string{p.metadata.Name, "2026-12-19T07:00:00Z", fmt.Sprint(p.metadata.Size), p.metadata.SHA256} {
			if !strings.Contains(caption, required) {
				t.Fatalf("caption missing approved field %q", required)
			}
		}
		for _, forbidden := range []string{"/srv/", "token", "synthetic-ciphertext", "manifest.json", "kek.bin"} {
			if strings.Contains(caption, forbidden) {
				t.Fatal("caption included disallowed content")
			}
		}
		return telegramOK(telegramTestChat, "private", 2), nil
	}))
	if err != nil {
		t.Fatal(err)
	}
	receipt, err := c.Deliver(t.Context(), p)
	if err != nil || receipt.MessageID != 2 || receipt.Mode != DeliveryArchive || calls != 2 {
		t.Fatalf("delivery failed: receipt=%+v, calls=%d, err=%v", receipt, calls, err)
	}
	if !bytes.Equal(p.ciphertext, original) {
		t.Fatal("delivery changed prepared bytes")
	}
}
func TestTelegramOversizedArchiveSendsOnlyMetadata(t *testing.T) {
	p := telegramMetadataFixture()
	calls := 0
	c, err := newTelegramClient(telegramTestToken, telegramTestChat, telegramTestTransport(func(r *http.Request) (*http.Response, error) {
		calls++
		telegramAssertURL(t, r, "sendMessage")
		fields, doc, _ := telegramFields(t, r)
		if doc != nil || len(fields) != 2 || fields["chat_id"] != fmt.Sprint(telegramTestChat) {
			t.Fatal("oversized delivery tried to send a document or unexpected fields")
		}
		if calls == 2 {
			for _, required := range []string{p.metadata.Name, p.metadata.SHA256, fmt.Sprint(p.metadata.Size), "2026-12-19T07:00:00Z", "файл не отправлен"} {
				if !strings.Contains(strings.ToLower(fields["text"]), strings.ToLower(required)) {
					t.Fatalf("metadata missing %q", required)
				}
			}
		}
		if calls > 2 {
			t.Fatal("unexpected retry")
		}
		return telegramOK(telegramTestChat, "private", int64(calls)), nil
	}))
	if err != nil {
		t.Fatal(err)
	}
	receipt, err := c.Deliver(t.Context(), p)
	if err != nil || calls != 2 || receipt.Mode != DeliveryMetadataOnly {
		t.Fatalf("metadata-only delivery failed: %+v %v", receipt, err)
	}
}
func TestTelegramInvalidConfiguration(t *testing.T) {
	for _, tc := range []struct {
		name, token string
		chat        int64
	}{
		{"empty token", "", telegramTestChat}, {"path token", "12:abc/../sendDocument", telegramTestChat}, {"query token", "12:abc?x=1", telegramTestChat}, {"fragment token", "12:abc#x", telegramTestChat}, {"newline token", "12:abc\r\nHost: evil", telegramTestChat}, {"space token", "12:abc def", telegramTestChat}, {"no bot number", "abc:def", telegramTestChat}, {"empty secret", "12:", telegramTestChat}, {"oversized token", "1:" + strings.Repeat("x", 255), telegramTestChat}, {"zero chat", telegramTestToken, 0}, {"group ID", telegramTestToken, -100123456},
	} {
		t.Run(tc.name, func(t *testing.T) {
			c, err := newTelegramClient(tc.token, tc.chat, telegramTestTransport(func(*http.Request) (*http.Response, error) {
				t.Fatal("invalid constructor sent a request")
				return nil, nil
			}))
			if c != nil {
				t.Fatal("invalid config returned client")
			}
			telegramAssertSafeError(t, err)
		})
	}
}
func TestTelegramClientFormattingRedactsToken(t *testing.T) {
	c, err := newTelegramClient(telegramTestToken, telegramTestChat, telegramTestTransport(func(*http.Request) (*http.Response, error) { t.Fatal("formatting sent request"); return nil, nil }))
	if err != nil {
		t.Fatal(err)
	}
	for _, format := range []string{"%v", "%+v", "%#v"} {
		if strings.Contains(fmt.Sprintf(format, c), "SYNTHETIC_TOKEN_ONLY") {
			t.Fatal("client formatting leaked token")
		}
	}
}
func TestTelegramProbeEveryAttemptAndPairIsBound(t *testing.T) {
	for _, tc := range []struct {
		token string
		chat  int64
	}{{telegramTestToken, telegramTestChat}, {"654321:OTHER_SYNTHETIC", telegramTestChat}, {telegramTestToken, telegramTestChat + 1}} {
		calls := 0
		c, err := newTelegramClient(tc.token, tc.chat, telegramTestTransport(func(r *http.Request) (*http.Response, error) {
			calls++
			want := "sendDocument"
			if calls%2 == 1 {
				want = "sendMessage"
			}
			if r.URL.Path != "/bot"+tc.token+"/"+want {
				t.Fatal("probe not bound to token")
			}
			fields, _, _ := telegramFields(t, r)
			if fields["chat_id"] != fmt.Sprint(tc.chat) {
				t.Fatal("probe or delivery not bound to chat")
			}
			return telegramOK(tc.chat, "private", int64(calls)), nil
		}))
		if err != nil {
			t.Fatal(err)
		}
		for i := 0; i < 2; i++ {
			if _, err := c.Deliver(t.Context(), telegramFixture()); err != nil {
				t.Fatal(err)
			}
		}
		if calls != 4 {
			t.Fatal("probe was incorrectly cached between attempts")
		}
	}
}
func TestTelegramUnverifiedDestinationStopsBeforeArchive(t *testing.T) {
	cases := []struct{ name, body string }{
		{"wrong ID", fmt.Sprintf(`{"ok":true,"result":{"message_id":1,"chat":{"id":%d,"type":"private"}}}`, telegramTestChat+1)},
		{"group", fmt.Sprintf(`{"ok":true,"result":{"message_id":1,"chat":{"id":%d,"type":"group"}}}`, telegramTestChat)},
		{"supergroup", fmt.Sprintf(`{"ok":true,"result":{"message_id":1,"chat":{"id":%d,"type":"supergroup"}}}`, telegramTestChat)},
		{"channel", fmt.Sprintf(`{"ok":true,"result":{"message_id":1,"chat":{"id":%d,"type":"channel"}}}`, telegramTestChat)},
		{"missing chat", `{"ok":true,"result":{"message_id":1}}`},
		{"missing message", fmt.Sprintf(`{"ok":true,"result":{"chat":{"id":%d,"type":"private"}}}`, telegramTestChat)},
		{"migration", `{"ok":false,"error_code":400,"description":"PRIVATE_RESPONSE_SENTINEL","parameters":{"migrate_to_chat_id":-100999}}`},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			calls := 0
			c, err := newTelegramClient(telegramTestToken, telegramTestChat, telegramTestTransport(func(r *http.Request) (*http.Response, error) {
				calls++
				telegramAssertURL(t, r, "sendMessage")
				return telegramTestResponse(200, tc.body), nil
			}))
			if err != nil {
				t.Fatal(err)
			}
			_, err = c.Deliver(t.Context(), telegramFixture())
			telegramAssertSafeError(t, err)
			if calls != 1 {
				t.Fatal("archive sent to an unverified destination")
			}
		})
	}
}
func TestTelegramDeliveryReceiptMustMatchExactPrivateChat(t *testing.T) {
	for _, metadataOnly := range []bool{false, true} {
		for _, tc := range []struct {
			name string
			chat int64
			typ  string
			id   int64
		}{{"wrong ID", telegramTestChat + 1, "private", 2}, {"group", telegramTestChat, "group", 2}, {"missing message", telegramTestChat, "private", 0}} {
			t.Run(fmt.Sprintf("metadata=%t/%s", metadataOnly, tc.name), func(t *testing.T) {
				calls := 0
				c, err := newTelegramClient(telegramTestToken, telegramTestChat, telegramTestTransport(func(*http.Request) (*http.Response, error) {
					calls++
					if calls == 1 {
						return telegramOK(telegramTestChat, "private", 1), nil
					}
					return telegramOK(tc.chat, tc.typ, tc.id), nil
				}))
				if err != nil {
					t.Fatal(err)
				}
				p := telegramFixture()
				if metadataOnly {
					p = telegramMetadataFixture()
				}
				receipt, err := c.Deliver(t.Context(), p)
				telegramAssertSafeError(t, err)
				if calls != 2 || receipt.MessageID != 0 {
					t.Fatal("invalid receipt treated as successful or retried")
				}
			})
		}
	}
}
func TestTelegramRedirectsAndMigrationsAreNeverFollowed(t *testing.T) {
	for _, step := range []int{1, 2} {
		for _, status := range []int{301, 302, 303, 307, 308} {
			t.Run(fmt.Sprintf("step%d/status%d", step, status), func(t *testing.T) {
				calls := 0
				c, err := newTelegramClient(telegramTestToken, telegramTestChat, telegramTestTransport(func(r *http.Request) (*http.Response, error) {
					calls++
					if calls < step {
						return telegramOK(telegramTestChat, "private", 1), nil
					}
					if calls > step {
						t.Fatal("redirect followed")
					}
					resp := telegramTestResponse(status, `PRIVATE_RESPONSE_SENTINEL`)
					resp.Header.Set("Location", "https://untrusted.example/bot"+telegramTestToken+"/sendDocument")
					return resp, nil
				}))
				if err != nil {
					t.Fatal(err)
				}
				_, err = c.Deliver(t.Context(), telegramFixture())
				telegramAssertSafeError(t, err)
				if calls != step {
					t.Fatal("unexpected redirect request or retry")
				}
			})
		}
	}
	for _, step := range []int{1, 2} {
		t.Run(fmt.Sprintf("migration%d", step), func(t *testing.T) {
			calls := 0
			c, err := newTelegramClient(telegramTestToken, telegramTestChat, telegramTestTransport(func(*http.Request) (*http.Response, error) {
				calls++
				if calls < step {
					return telegramOK(telegramTestChat, "private", 1), nil
				}
				return telegramTestResponse(400, `{"ok":false,"error_code":400,"parameters":{"migrate_to_chat_id":-100999},"description":"PRIVATE_RESPONSE_SENTINEL"}`), nil
			}))
			if err != nil {
				t.Fatal(err)
			}
			_, err = c.Deliver(t.Context(), telegramFixture())
			telegramAssertSafeError(t, err)
			if calls != step {
				t.Fatal("migration was followed")
			}
		})
	}
}
func TestTelegramRetryableFailuresCarryRetryAfterWithoutRetry(t *testing.T) {
	for _, step := range []int{1, 2} {
		for _, tc := range []struct {
			name         string
			status       int
			header, body string
			wait         time.Duration
		}{
			{"HTTP header", 429, "7", `{"ok":false,"error_code":429}`, 7 * time.Second},
			{"JSON seconds", 429, "", `{"ok":false,"error_code":429,"parameters":{"retry_after":11}}`, 11 * time.Second},
			{"JSON API code", 200, "", `{"ok":false,"error_code":429,"parameters":{"retry_after":13}}`, 13 * time.Second},
			{"both max", 429, "19", `{"ok":false,"error_code":429,"parameters":{"retry_after":2}}`, 19 * time.Second},
			{"JSON wins", 429, "2", `{"ok":false,"error_code":429,"parameters":{"retry_after":23}}`, 23 * time.Second},
			{"invalid header", 429, "NaN", `{"ok":false,"error_code":429,"parameters":{"retry_after":3}}`, 3 * time.Second},
			{"HTTP unavailable header", 503, "17", `{"ok":false,"error_code":503}`, 17 * time.Second},
			{"HTTP unavailable JSON", 503, "", `{"ok":false,"error_code":503,"parameters":{"retry_after":29}}`, 29 * time.Second},
			{"API unavailable JSON", 200, "", `{"ok":false,"error_code":503,"parameters":{"retry_after":31}}`, 31 * time.Second},
		} {
			t.Run(fmt.Sprintf("step%d/%s", step, tc.name), func(t *testing.T) {
				calls := 0
				c, err := newTelegramClient(telegramTestToken, telegramTestChat, telegramTestTransport(func(*http.Request) (*http.Response, error) {
					calls++
					if calls < step {
						return telegramOK(telegramTestChat, "private", 1), nil
					}
					r := telegramTestResponse(tc.status, tc.body)
					r.Header.Set("Retry-After", tc.header)
					return r, nil
				}))
				if err != nil {
					t.Fatal(err)
				}
				_, err = c.Deliver(t.Context(), telegramFixture())
				te := telegramAssertSafeError(t, err)
				if !te.Retryable || te.RetryAfter != tc.wait || calls != step {
					t.Fatalf("bad rate limit: retryable=%t wait=%s calls=%d", te.Retryable, te.RetryAfter, calls)
				}
			})
		}
	}
}
func TestTelegramTransportFailureIsSanitizedAndNeverRetried(t *testing.T) {
	for _, step := range []int{1, 2} {
		for _, cause := range []error{errors.New("RAW_TRANSPORT_SENTINEL " + telegramTestToken + " /srv/private-backup"), context.DeadlineExceeded, &url.Error{Op: "Post", URL: "https://api.telegram.org/bot" + telegramTestToken + "/sendDocument", Err: errors.New("RAW_TRANSPORT_SENTINEL")}} {
			t.Run(fmt.Sprintf("step%d/%T", step, cause), func(t *testing.T) {
				calls := 0
				c, err := newTelegramClient(telegramTestToken, telegramTestChat, telegramTestTransport(func(*http.Request) (*http.Response, error) {
					calls++
					if calls < step {
						return telegramOK(telegramTestChat, "private", 1), nil
					}
					return nil, cause
				}))
				if err != nil {
					t.Fatal(err)
				}
				receipt, err := c.Deliver(t.Context(), telegramFixture())
				telegramAssertSafeError(t, err)
				if receipt.MessageID != 0 || calls != step {
					t.Fatal("lost response wrongly succeeded or retried automatically")
				}
			})
		}
	}
}
func TestTelegramMalformedResponsesAreSanitized(t *testing.T) {
	for _, step := range []int{1, 2} {
		for _, body := range []string{"PRIVATE_RESPONSE_SENTINEL", `{"ok":true,"result":`, `null`, `{}`, `{"ok":false,"error_code":401,"description":"PRIVATE_RESPONSE_SENTINEL"}`, fmt.Sprintf(`{"ok":true,"result":{"message_id":2,"chat":{"id":%d,"type":"private"}}} {"extra":"PRIVATE_RESPONSE_SENTINEL"}`, telegramTestChat), strings.Repeat("PRIVATE_RESPONSE_SENTINEL", 100000)} {
			t.Run(fmt.Sprintf("step%d/%d", step, len(body)), func(t *testing.T) {
				calls := 0
				c, err := newTelegramClient(telegramTestToken, telegramTestChat, telegramTestTransport(func(*http.Request) (*http.Response, error) {
					calls++
					if calls < step {
						return telegramOK(telegramTestChat, "private", 1), nil
					}
					return telegramTestResponse(200, body), nil
				}))
				if err != nil {
					t.Fatal(err)
				}
				_, err = c.Deliver(t.Context(), telegramFixture())
				telegramAssertSafeError(t, err)
				if calls != step {
					t.Fatal("malformed response caused retry")
				}
			})
		}
	}
}
func TestTelegramInvalidPreparedDeliveryNeverCallsTransport(t *testing.T) {
	tests := []struct {
		name   string
		mutate func(*PreparedDelivery)
	}{
		{"zero", func(p *PreparedDelivery) { *p = PreparedDelivery{} }},
		{"bad digest", func(p *PreparedDelivery) { p.metadata.SHA256 = strings.Repeat("0", 64) }},
		{"bad size", func(p *PreparedDelivery) { p.metadata.Size++ }},
		{"path name", func(p *PreparedDelivery) { p.metadata.Name = "/srv/private-backup.age" }},
		{"zero timestamp", func(p *PreparedDelivery) { p.metadata.CreatedAt = time.Time{} }},
		{"missing snapshot", func(p *PreparedDelivery) { p.ciphertext = nil }},
		{"metadata too small", func(p *PreparedDelivery) { p.metadata.Mode = DeliveryMetadataOnly; p.ciphertext = nil }},
		{"unknown mode", func(p *PreparedDelivery) { p.metadata.Mode = "unexpected" }},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			p := telegramFixture()
			tc.mutate(&p)
			calls := 0
			c, err := newTelegramClient(telegramTestToken, telegramTestChat, telegramTestTransport(func(*http.Request) (*http.Response, error) {
				calls++
				return telegramOK(telegramTestChat, "private", 1), nil
			}))
			if err != nil {
				t.Fatal(err)
			}
			_, err = c.Deliver(t.Context(), p)
			telegramAssertSafeError(t, err)
			if calls != 0 {
				t.Fatal("invalid source reached transport")
			}
		})
	}
}
func TestTelegramCancelledContextNeverCallsTransport(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	calls := 0
	c, err := newTelegramClient(telegramTestToken, telegramTestChat, telegramTestTransport(func(*http.Request) (*http.Response, error) {
		calls++
		return telegramOK(telegramTestChat, "private", 1), nil
	}))
	if err != nil {
		t.Fatal(err)
	}
	_, err = c.Deliver(ctx, telegramFixture())
	telegramAssertSafeError(t, err)
	if calls != 0 {
		t.Fatal("cancelled operation sent request")
	}
}
func TestTelegramFailureDoesNotMutatePreparedDelivery(t *testing.T) {
	p := telegramFixture()
	before := p.Metadata()
	original := append([]byte(nil), p.ciphertext...)
	c, err := newTelegramClient(telegramTestToken, telegramTestChat, telegramTestTransport(func(*http.Request) (*http.Response, error) {
		return telegramTestResponse(503, `{"ok":false,"description":"PRIVATE_RESPONSE_SENTINEL"}`), nil
	}))
	if err != nil {
		t.Fatal(err)
	}
	_, err = c.Deliver(t.Context(), p)
	telegramAssertSafeError(t, err)
	if !reflect.DeepEqual(before, p.Metadata()) || !bytes.Equal(original, p.ciphertext) {
		t.Fatal("delivery failure changed local backup snapshot or checksum")
	}
}

// This body fails after a response fragment to model EOF/lost-response cases
// independently of failures before any response headers have arrived.
type telegramFailingBody struct{ closed bool }

func (b *telegramFailingBody) Read(dst []byte) (int, error) {
	return copy(dst, []byte(`{"ok":true,"PRIVATE_RESPONSE_SENTINEL":"`+telegramTestToken)), errors.New("RAW_TRANSPORT_SENTINEL /srv/private-backup " + telegramTestToken)
}
func (b *telegramFailingBody) Close() error { b.closed = true; return nil }
func TestTelegramResponseReadFailureIsSanitizedAndClosed(t *testing.T) {
	for _, step := range []int{1, 2} {
		t.Run(fmt.Sprint(step), func(t *testing.T) {
			calls := 0
			body := &telegramFailingBody{}
			c, err := newTelegramClient(telegramTestToken, telegramTestChat, telegramTestTransport(func(*http.Request) (*http.Response, error) {
				calls++
				if calls < step {
					return telegramOK(telegramTestChat, "private", 1), nil
				}
				return &http.Response{StatusCode: 200, Header: make(http.Header), Body: body}, nil
			}))
			if err != nil {
				t.Fatal(err)
			}
			_, err = c.Deliver(t.Context(), telegramFixture())
			telegramAssertSafeError(t, err)
			if calls != step || !body.closed {
				t.Fatal("response read failure retried or leaked response body")
			}
		})
	}
}

type telegramCountingBody struct {
	n      int
	closed bool
}

func (b *telegramCountingBody) Read(dst []byte) (int, error) {
	for i := range dst {
		dst[i] = 'x'
	}
	b.n += len(dst)
	return len(dst), nil
}
func (b *telegramCountingBody) Close() error { b.closed = true; return nil }
func TestTelegramResponseReadIsBounded(t *testing.T) {
	body := &telegramCountingBody{}
	c, err := newTelegramClient(telegramTestToken, telegramTestChat, telegramTestTransport(func(*http.Request) (*http.Response, error) {
		return &http.Response{StatusCode: 200, Header: make(http.Header), Body: body}, nil
	}))
	if err != nil {
		t.Fatal(err)
	}
	_, err = c.Deliver(t.Context(), telegramFixture())
	telegramAssertSafeError(t, err)
	if body.n > telegramResponseLimit+1 || !body.closed {
		t.Fatal("unbounded response read or response not closed")
	}
}
func TestTelegramRetryAfterDateAndOverflow(t *testing.T) {
	now := time.Date(2026, 12, 19, 7, 0, 0, 0, time.UTC)
	for _, tc := range []struct {
		name, header string
		seconds      int64
		want         time.Duration
	}{
		{"date", now.Add(30 * time.Second).Format(http.TimeFormat), 0, 30 * time.Second},
		{"stale date", now.Add(-time.Second).Format(http.TimeFormat), 0, 0},
		{"negative header", "-1", 0, 0},
		{"negative JSON", "", -1, 0},
		{"JSON overflow", "", 1<<63 - 1, time.Duration(1<<63 - 1)},
		{"header overflow", "9223372036854775807", 0, time.Duration(1<<63 - 1)},
		{"bad header", "PRIVATE_RESPONSE_SENTINEL", 0, 0},
		{"date and JSON", now.Add(time.Second).Format(http.TimeFormat), 5, 5 * time.Second},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := telegramRetryAfter(tc.header, tc.seconds, now); got != tc.want {
				t.Fatalf("got wait %s, want %s", got, tc.want)
			}
		})
	}
}
func TestTelegramConstructorsAndZeroValuesAreSafe(t *testing.T) {
	c, err := NewTelegramClient(telegramTestToken, telegramTestChat)
	if err != nil {
		t.Fatal(err)
	}
	transport, ok := c.http.Transport.(*http.Transport)
	if !ok || transport.Proxy != nil || c.http.Timeout <= 0 || transport.TLSHandshakeTimeout <= 0 || transport.ResponseHeaderTimeout <= 0 {
		t.Fatal("production client lacks bounded direct transport")
	}
	if transport.TLSClientConfig != nil && transport.TLSClientConfig.InsecureSkipVerify {
		t.Fatal("production TLS verification disabled")
	}
	if c.http.CheckRedirect == nil || c.http.CheckRedirect(nil, nil) != http.ErrUseLastResponse {
		t.Fatal("production client allows redirects")
	}
	_, err = newTelegramClient(telegramTestToken, telegramTestChat, nil)
	telegramAssertSafeError(t, err)
	for _, client := range []*TelegramClient{nil, {}} {
		_, err := client.Deliver(t.Context(), telegramFixture())
		telegramAssertSafeError(t, err)
	}
	_, err = c.Deliver(nil, telegramFixture())
	telegramAssertSafeError(t, err)
}
func TestTelegramArchiveInclusiveLimit(t *testing.T) {
	p := telegramFixture()
	p.ciphertext = make([]byte, DeliveryMaxBytes)
	p.metadata.Size = DeliveryMaxBytes
	sum := sha256.Sum256(p.ciphertext)
	p.metadata.SHA256 = hex.EncodeToString(sum[:])
	if !validTelegramDelivery(p) {
		t.Fatal("exactly 50,000,000-byte verified snapshot rejected")
	}
	p.metadata.Size++
	if validTelegramDelivery(p) {
		t.Fatal("archive larger than 50,000,000 accepted")
	}
	p.ciphertext = nil
	p.metadata.Mode = DeliveryMetadataOnly
	if !validTelegramDelivery(p) {
		t.Fatal("oversized metadata-only mode rejected")
	}
	p.metadata.Size = DeliveryMaxBytes
	if validTelegramDelivery(p) {
		t.Fatal("metadata-only mode incorrectly used at inclusive file limit")
	}
}
func TestTelegramConcurrentDeliveriesKeepSnapshotAndPair(t *testing.T) {
	var calls atomic.Int64
	p := telegramFixture()
	original := append([]byte(nil), p.ciphertext...)
	c, err := newTelegramClient(telegramTestToken, telegramTestChat, telegramTestTransport(func(r *http.Request) (*http.Response, error) {
		call := calls.Add(1)
		method := "sendDocument"
		if strings.HasSuffix(r.URL.Path, "/sendMessage") {
			method = "sendMessage"
		}
		telegramAssertURL(t, r, method)
		fields, doc, _ := telegramFields(t, r)
		if fields["chat_id"] != fmt.Sprint(telegramTestChat) {
			t.Fatal("concurrent call changed destination")
		}
		if method == "sendDocument" && !bytes.Equal(doc, original) {
			t.Fatal("concurrent call changed snapshot")
		}
		return telegramOK(telegramTestChat, "private", call), nil
	}))
	if err != nil {
		t.Fatal(err)
	}
	const attempts = 8
	var wg sync.WaitGroup
	errs := make(chan error, attempts)
	for i := 0; i < attempts; i++ {
		wg.Add(1)
		go func() { defer wg.Done(); _, err := c.Deliver(t.Context(), p); errs <- err }()
	}
	wg.Wait()
	close(errs)
	for err := range errs {
		if err != nil {
			t.Fatal(err)
		}
	}
	if calls.Load() != attempts*2 || !bytes.Equal(original, p.ciphertext) {
		t.Fatal("concurrent delivery missed fresh probes or mutated source")
	}
}

func TestTelegramConsumesPrepareDeliverySnapshotAfterSourceDisappears(t *testing.T) {
	data := []byte("synthetic-only published ciphertext snapshot")
	result := testDeliveryBytes(t, data)
	p, err := result.PrepareDelivery(t.Context())
	if err != nil {
		t.Fatal(err)
	}
	if err := os.Remove(result.Path); err != nil {
		t.Fatal(err)
	}
	calls := 0
	c, err := newTelegramClient(telegramTestToken, telegramTestChat, telegramTestTransport(func(r *http.Request) (*http.Response, error) {
		calls++
		fields, document, filename := telegramFields(t, r)
		if calls == 2 {
			if !bytes.Equal(document, data) || filename != p.Metadata().Name {
				t.Fatal("transport reopened path or sent different snapshot")
			}
			if strings.Contains(fields["caption"], result.Path) || strings.Contains(fields["caption"], privateBackupMarker) {
				t.Fatal("server path escaped into caption")
			}
		}
		return telegramOK(telegramTestChat, "private", int64(calls)), nil
	}))
	if err != nil {
		t.Fatal(err)
	}
	if _, err := c.Deliver(t.Context(), p); err != nil {
		t.Fatal(err)
	}
	if calls != 2 {
		t.Fatal("unexpected transport request count")
	}
}
