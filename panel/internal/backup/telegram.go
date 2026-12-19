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
	"mime/multipart"
	"net"
	"net/http"
	"regexp"
	"strconv"
	"strings"
	"time"
)

const telegramOrigin = "https://api.telegram.org"
const telegramResponseLimit = 64 * 1024
const telegramProbeText = "Mimas: проверка личного чата для доставки резервных копий. Данных копии нет."

var telegramTokenPattern = regexp.MustCompile(`^[0-9]+:[A-Za-z0-9_-]+$`)

// TelegramError contains only safe outcome codes, never Telegram descriptions,
// transport errors, request URLs, tokens or response bodies. No cause is wrapped.
// RetryAfter is a lower bound for a future scheduler, not an automatic retry.
type TelegramError struct {
	Kind       string
	StatusCode int
	RetryAfter time.Duration
	Retryable  bool
}

func (e *TelegramError) Error() string { return "backup Telegram delivery: " + e.Kind }

// TelegramReceipt confirms the response's message ID and delivery mode. It is
// not an exactly-once guarantee: a lost response can leave a delivered message.
type TelegramReceipt struct {
	MessageID int64
	Mode      DeliveryMode
}

// TelegramClient binds an immutable token/chat pair. Each delivery first sends
// a harmless probe with this same pair. There are no setters, stored probes,
// redirects, polling, configuration persistence or automatic retries.
type TelegramClient struct {
	token  string
	chatID int64
	http   *http.Client
}

func (*TelegramClient) Format(s fmt.State, _ rune) {
	_, _ = io.WriteString(s, "[backup Telegram client redacted]")
}

// NewTelegramClient creates the isolated ADR-0029 transport. Calling this
// constructor performs no I/O. No running application enables it yet.
func NewTelegramClient(token string, chatID int64) (*TelegramClient, error) {
	transport := &http.Transport{
		DialContext:           (&net.Dialer{Timeout: 10 * time.Second, KeepAlive: 30 * time.Second}).DialContext,
		ForceAttemptHTTP2:     true,
		MaxIdleConns:          10,
		IdleConnTimeout:       90 * time.Second,
		TLSHandshakeTimeout:   10 * time.Second,
		ResponseHeaderTimeout: 30 * time.Second,
		ExpectContinueTimeout: time.Second,
	}
	return newTelegramClient(token, chatID, transport)
}

// Tests inject a synthetic RoundTripper without exposing alternate endpoints
// as production configuration. Requests still target the fixed HTTPS origin.
func newTelegramClient(token string, chatID int64, transport http.RoundTripper) (*TelegramClient, error) {
	if chatID <= 0 || len(token) > 256 || !telegramTokenPattern.MatchString(token) || transport == nil {
		return nil, &TelegramError{Kind: "configuration"}
	}
	return &TelegramClient{token: token, chatID: chatID, http: &http.Client{
		Transport: transport,
		Timeout:   2 * time.Minute,
		CheckRedirect: func(*http.Request, []*http.Request) error {
			return http.ErrUseLastResponse
		},
	}}, nil
}

// Deliver uses only the verified snapshot from PrepareDelivery, never a file
// path. A fresh harmless probe must confirm the exact private chat before any
// archive metadata or bytes are transmitted. Receipt verification after the
// final send cannot undo an already delivered message if its response is lost
// or inconsistent. A future caller must tolerate duplicates on retry.
func (c *TelegramClient) Deliver(ctx context.Context, prepared PreparedDelivery) (TelegramReceipt, error) {
	if c == nil || c.http == nil || ctx == nil {
		return TelegramReceipt{}, &TelegramError{Kind: "configuration"}
	}
	if ctx.Err() != nil {
		return TelegramReceipt{}, &TelegramError{Kind: "cancelled"}
	}
	m := prepared.metadata
	if !validTelegramDelivery(prepared) {
		return TelegramReceipt{}, &TelegramError{Kind: "source"}
	}
	if _, err := c.sendText(ctx, telegramProbeText); err != nil {
		return TelegramReceipt{}, err
	}

	text := fmt.Sprintf("%s\nUTC: %s\nРазмер: %d байт\nSHA-256: %s", m.Name, m.CreatedAt.UTC().Format(time.RFC3339Nano), m.Size, m.SHA256)
	var messageID int64
	var err error
	if m.Mode == DeliveryMetadataOnly {
		messageID, err = c.sendText(ctx, text+"\nФайл не отправлен: превышен предел 50 000 000 байт.")
	} else {
		var body bytes.Buffer
		form := multipart.NewWriter(&body)
		if err = form.WriteField("chat_id", strconv.FormatInt(c.chatID, 10)); err == nil {
			err = form.WriteField("caption", text)
		}
		if err == nil {
			_, err = form.CreateFormFile("document", m.Name)
		}
		prefixLength := body.Len()
		if err == nil {
			err = form.Close()
		}
		if err != nil {
			return TelegramReceipt{}, &TelegramError{Kind: "source"}
		}
		// Keep only the multipart envelope in the buffer. The snapshot itself
		// is streamed without another allocation proportional to archive size.
		envelope := body.Bytes()
		input := io.MultiReader(bytes.NewReader(envelope[:prefixLength]), bytes.NewReader(prepared.ciphertext), bytes.NewReader(envelope[prefixLength:]))
		messageID, err = c.request(ctx, "sendDocument", form.FormDataContentType(), input, int64(len(envelope))+m.Size)
	}
	if err != nil {
		return TelegramReceipt{}, err
	}
	return TelegramReceipt{MessageID: messageID, Mode: m.Mode}, nil
}

func validTelegramDelivery(p PreparedDelivery) bool {
	m := p.metadata
	if !generationPattern.MatchString(m.Name) || m.CreatedAt.IsZero() || m.Size <= 0 || m.Size > archiveMaxCiphertext || len(m.SHA256) != 64 {
		return false
	}
	digest, err := hex.DecodeString(m.SHA256)
	if err != nil || hex.EncodeToString(digest) != m.SHA256 {
		return false
	}
	switch m.Mode {
	case DeliveryArchive:
		if m.Size > DeliveryMaxBytes || int64(len(p.ciphertext)) != m.Size {
			return false
		}
		sum := sha256.Sum256(p.ciphertext)
		return hex.EncodeToString(sum[:]) == m.SHA256
	case DeliveryMetadataOnly:
		return m.Size > DeliveryMaxBytes && p.ciphertext == nil
	default:
		return false
	}
}

func (c *TelegramClient) sendText(ctx context.Context, text string) (int64, error) {
	body, err := json.Marshal(struct {
		ChatID int64  `json:"chat_id"`
		Text   string `json:"text"`
	}{c.chatID, text})
	if err != nil {
		return 0, &TelegramError{Kind: "source"}
	}
	return c.request(ctx, "sendMessage", "application/json", bytes.NewReader(body), int64(len(body)))
}

type telegramAPIEnvelope struct {
	OK         bool `json:"ok"`
	ErrorCode  int  `json:"error_code"`
	Parameters struct {
		RetryAfter      int64 `json:"retry_after"`
		MigrateToChatID int64 `json:"migrate_to_chat_id"`
	} `json:"parameters"`
	Result struct {
		MessageID int64 `json:"message_id"`
		Chat      struct {
			ID   int64  `json:"id"`
			Type string `json:"type"`
		} `json:"chat"`
	} `json:"result"`
}

func (c *TelegramClient) request(ctx context.Context, method, contentType string, body io.Reader, length int64) (int64, error) {
	request, err := http.NewRequestWithContext(ctx, http.MethodPost, telegramOrigin+"/bot"+c.token+"/"+method, body)
	if err != nil {
		return 0, &TelegramError{Kind: "configuration"}
	}
	request.Header.Set("Content-Type", contentType)
	request.ContentLength = length
	// A POST must never gain automatic replay semantics through GetBody.
	request.GetBody = nil
	response, err := c.http.Do(request)
	if err != nil {
		kind := "transport"
		retryable := true
		var timeout net.Error
		switch {
		case errors.Is(err, context.Canceled):
			kind, retryable = "cancelled", false
		case errors.Is(err, context.DeadlineExceeded), errors.As(err, &timeout) && timeout.Timeout():
			kind = "timeout"
		}
		return 0, &TelegramError{Kind: kind, Retryable: retryable}
	}
	defer response.Body.Close()
	status := response.StatusCode
	if status >= 300 && status <= 399 {
		return 0, &TelegramError{Kind: "redirect", StatusCode: status}
	}
	data, readErr := io.ReadAll(io.LimitReader(response.Body, telegramResponseLimit+1))
	var result telegramAPIEnvelope
	valid := readErr == nil && len(data) <= telegramResponseLimit && json.Unmarshal(data, &result) == nil
	if valid && result.Parameters.MigrateToChatID != 0 {
		return 0, &TelegramError{Kind: "migration", StatusCode: status}
	}
	if !valid {
		result = telegramAPIEnvelope{}
	}
	if status == http.StatusTooManyRequests || valid && result.ErrorCode == http.StatusTooManyRequests {
		return 0, &TelegramError{Kind: "rate_limited", StatusCode: status, Retryable: true,
			RetryAfter: telegramRetryAfter(response.Header.Get("Retry-After"), result.Parameters.RetryAfter, time.Now())}
	}
	if status != http.StatusOK {
		failure := &TelegramError{Kind: "rejected", StatusCode: status, Retryable: status >= 500 && status <= 599}
		if failure.Retryable {
			failure.RetryAfter = telegramRetryAfter(response.Header.Get("Retry-After"), result.Parameters.RetryAfter, time.Now())
		}
		return 0, failure
	}
	if !valid {
		return 0, &TelegramError{Kind: "response", StatusCode: status, Retryable: true}
	}
	if !result.OK {
		failure := &TelegramError{Kind: "rejected", StatusCode: status, Retryable: result.ErrorCode >= 500 && result.ErrorCode <= 599}
		if failure.Retryable {
			failure.RetryAfter = telegramRetryAfter(response.Header.Get("Retry-After"), result.Parameters.RetryAfter, time.Now())
		}
		return 0, failure
	}
	if result.Result.Chat.ID != c.chatID || result.Result.Chat.Type != "private" {
		return 0, &TelegramError{Kind: "chat", StatusCode: status}
	}
	if result.Result.MessageID <= 0 {
		return 0, &TelegramError{Kind: "response", StatusCode: status, Retryable: true}
	}
	return result.Result.MessageID, nil
}

func telegramRetryAfter(header string, seconds int64, now time.Time) time.Duration {
	const maxDuration = time.Duration(1<<63 - 1)
	delta := func(seconds int64) time.Duration {
		if seconds <= 0 {
			return 0
		}
		if seconds > int64(maxDuration/time.Second) {
			return maxDuration
		}
		return time.Duration(seconds) * time.Second
	}
	wait := delta(seconds)
	header = strings.TrimSpace(header)
	if n, err := strconv.ParseInt(header, 10, 64); err == nil {
		if candidate := delta(n); candidate > wait {
			wait = candidate
		}
	} else if date, err := http.ParseTime(header); err == nil {
		if candidate := date.Sub(now); candidate > wait {
			wait = candidate
		}
	}
	return wait
}
