package channel

import (
	"bufio"
	"bytes"
	"encoding/json"
	"errors"
	"io"
	"net/http"
)

// A0 resource budgets, not production AuthorizationLease or capacity limits.
const (
	maxEnvelopeBytes    = 1 << 20
	maxPollRequestBytes = 1 << 20
	maxPollReplyBytes   = 4 << 20
	maxPollEnvelopes    = streamCommandWindow
	maxStreamPadding    = 4 << 10
)

var ErrMessageTooLarge = errors.New("control message exceeds byte or batch limit")

func marshalWithinLimit(value any, limit int) ([]byte, error) {
	data, err := json.Marshal(value)
	if err != nil {
		return nil, err
	}
	if len(data) > limit {
		return nil, ErrMessageTooLarge
	}
	return data, nil
}

func writeEnvelope(writer io.Writer, env Envelope) error {
	data, err := marshalWithinLimit(env, maxEnvelopeBytes)
	if err != nil {
		return err // No partial frame is written on size/serialization failure.
	}
	data = append(data, '\n')
	n, err := writer.Write(data)
	if err == nil && n != len(data) {
		err = io.ErrShortWrite
	}
	return err
}

// Read a finite HTTP body completely before parsing. Decode(LimitReader(...))
// alone accepts a valid prefix and can silently ignore an oversized suffix.
func decodeOneJSON(reader io.Reader, limit int, target any) error {
	data, err := io.ReadAll(io.LimitReader(reader, int64(limit)+1))
	if err != nil {
		return err
	}
	if len(data) > limit {
		return ErrMessageTooLarge
	}
	return json.Unmarshal(data, target)
}

func wireRequestError(writer http.ResponseWriter, err error) {
	status := http.StatusBadRequest
	if errors.Is(err, ErrMessageTooLarge) {
		status = http.StatusRequestEntityTooLarge
	} else if readTimedOut(err) {
		status = http.StatusRequestTimeout
	}
	http.Error(writer, "invalid control message", status)
}

// Bound one JSON object before unmarshalling it. Framing only tracks strings
// and container depth; encoding/json still validates the complete syntax.
// Multiline and adjacent objects remain compatible with json.Decoder peers.
// The stream as a whole has no cumulative byte limit.
type envelopeDecoder struct{ reader *bufio.Reader }

func newEnvelopeDecoder(reader io.Reader) *envelopeDecoder {
	return &envelopeDecoder{bufio.NewReaderSize(reader, 4096)}
}

func (decoder *envelopeDecoder) Decode(target *Envelope) error {
	data := make([]byte, 0, 4096)
	depth, padding := 0, 0
	quoted, escaped := false, false
	for {
		b, err := decoder.reader.ReadByte()
		if err != nil {
			if err == io.EOF && depth != 0 {
				return io.ErrUnexpectedEOF
			}
			return err
		}
		if len(data) == 0 {
			if b == ' ' || b == '\n' || b == '\r' || b == '\t' {
				padding++
				if padding > maxStreamPadding {
					return ErrMessageTooLarge
				}
				continue
			}
			if b != '{' {
				return errors.New("control envelope must be a JSON object")
			}
		}
		if len(data) >= maxEnvelopeBytes {
			return ErrMessageTooLarge
		}
		if len(data) == cap(data) {
			nextCapacity := min(2*cap(data), maxEnvelopeBytes)
			next := make([]byte, len(data), nextCapacity)
			copy(next, data)
			data = next
		}
		data = append(data, b)
		if quoted {
			if escaped {
				escaped = false
			} else if b == '\\' {
				escaped = true
			} else if b == '"' {
				quoted = false
			}
			continue
		}
		switch b {
		case '"':
			quoted = true
		case '{', '[':
			depth++
		case '}', ']':
			depth--
			if depth == 0 {
				return json.Unmarshal(data, target)
			}
		}
	}
}

// Count before allocating a typed []Envelope: an array of many tiny objects
// otherwise amplifies a bounded HTTP body into a much larger allocation.
func decodeEnvelopeArray(raw json.RawMessage) ([]Envelope, error) {
	if len(raw) == 0 || bytes.Equal(bytes.TrimSpace(raw), []byte("null")) {
		return nil, nil
	}
	decoder := json.NewDecoder(bytes.NewReader(raw))
	token, err := decoder.Token()
	if err != nil || token != json.Delim('[') {
		return nil, errors.New("envelope batch must be an array")
	}
	var out []Envelope
	for decoder.More() {
		if len(out) >= maxPollEnvelopes {
			return nil, ErrMessageTooLarge
		}
		var item json.RawMessage
		if err := decoder.Decode(&item); err != nil {
			return nil, err
		}
		if len(item) > maxEnvelopeBytes {
			return nil, ErrMessageTooLarge
		}
		var env Envelope
		if err := json.Unmarshal(item, &env); err != nil {
			return nil, err
		}
		out = append(out, env)
	}
	if _, err := decoder.Token(); err != nil {
		return nil, err
	}
	return out, nil
}

func readPollRequest(reader io.Reader) (pollRequest, error) {
	var raw struct {
		Hello, Acks, Heartbeat json.RawMessage
	}
	var request pollRequest
	if err := decodeOneJSON(reader, maxPollRequestBytes, &raw); err != nil {
		return request, err
	}
	if err := json.Unmarshal(raw.Hello, &request.Hello); err != nil {
		return request, err
	}
	var err error
	request.Acks, err = decodeEnvelopeArray(raw.Acks)
	if err != nil {
		return request, err
	}
	if len(raw.Heartbeat) != 0 {
		err = json.Unmarshal(raw.Heartbeat, &request.Heartbeat)
	}
	return request, err
}

func readPollResponse(reader io.Reader) (pollResponse, error) {
	var raw struct{ Commands json.RawMessage }
	if err := decodeOneJSON(reader, maxPollReplyBytes, &raw); err != nil {
		return pollResponse{}, err
	}
	commands, err := decodeEnvelopeArray(raw.Commands)
	return pollResponse{Commands: commands}, err
}
