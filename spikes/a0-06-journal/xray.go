package journal

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"strconv"
	"strings"
)

// ParseXrayStats decodes `xray api statsquery -pattern user>>>` output into
// exact per-user counters. Protobuf JSON may encode int64 as a string and
// omits zero values. Anything ambiguous is an error, never a guessed zero.
func ParseXrayStats(data []byte) (map[string]Counters, error) {
	var response struct {
		Stat []struct {
			Name  string          `json:"name"`
			Value json.RawMessage `json:"value"`
		} `json:"stat"`
	}
	if err := strictUnmarshal(data, &response); err != nil {
		return nil, fmt.Errorf("statsquery: %w", err)
	}
	type seen struct{ up, down bool }
	result := map[string]Counters{}
	present := map[string]*seen{}
	for _, row := range response.Stat {
		parts := strings.Split(row.Name, ">>>")
		if len(parts) != 4 || parts[0] != "user" || parts[1] == "" || parts[2] != "traffic" {
			return nil, fmt.Errorf("statsquery: unexpected counter %q", row.Name)
		}
		value, err := exactCounter(row.Value)
		if err != nil {
			return nil, fmt.Errorf("statsquery %q: %w", row.Name, err)
		}
		user := parts[1]
		if present[user] == nil {
			present[user] = &seen{}
		}
		c := result[user]
		switch parts[3] {
		case "uplink":
			if present[user].up {
				return nil, fmt.Errorf("statsquery: duplicate %q", row.Name)
			}
			present[user].up, c.Up = true, value
		case "downlink":
			if present[user].down {
				return nil, fmt.Errorf("statsquery: duplicate %q", row.Name)
			}
			present[user].down, c.Down = true, value
		default:
			return nil, fmt.Errorf("statsquery: unexpected direction %q", row.Name)
		}
		result[user] = c
	}
	for user, s := range present {
		if !s.up || !s.down {
			return nil, fmt.Errorf("statsquery: user %q lacks one direction", user)
		}
	}
	return result, nil
}

func exactCounter(raw json.RawMessage) (uint64, error) {
	if len(raw) == 0 {
		return 0, nil // omitted protobuf zero
	}
	text := string(raw)
	if strings.HasPrefix(text, `"`) {
		if err := json.Unmarshal(raw, &text); err != nil {
			return 0, err
		}
	}
	// ParseUint (base 10) accepts only ASCII digits: no sign, dot or exponent.
	value, err := strconv.ParseUint(text, 10, 64)
	if err != nil {
		return 0, errors.New("counter must be a nonnegative integer")
	}
	if value > math.MaxInt64 {
		return 0, errors.New("counter exceeds int64")
	}
	return value, nil
}

type panelFile struct {
	SHA256  string          `json:"sha256"`
	Records json.RawMessage `json:"records"`
}

// SavePanel persists every applied batch atomically; a real panel would use
// one database transaction per ingest instead.
func SavePanel(path string, p *Panel) error {
	var records []Batch
	for _, node := range sortedKeys(p.records) {
		records = append(records, p.Records(node)...)
	}
	raw, err := json.Marshal(records)
	if err != nil {
		return err
	}
	sum := sha256.Sum256(raw)
	data, err := json.Marshal(panelFile{SHA256: hex.EncodeToString(sum[:]), Records: raw})
	if err != nil {
		return err
	}
	return FileStore{Path: path}.Save(data)
}

// LoadPanel rebuilds the ledger by re-applying the stored batches.
func LoadPanel(path string) (*Panel, error) {
	data, err := FileStore{Path: path}.Load()
	if err != nil {
		return nil, err
	}
	var file panelFile
	if err := strictUnmarshal(data, &file); err != nil {
		return nil, fmt.Errorf("%w: %v", ErrCorrupt, err)
	}
	sum := sha256.Sum256(file.Records)
	if hex.EncodeToString(sum[:]) != file.SHA256 {
		return nil, fmt.Errorf("%w: panel checksum mismatch", ErrCorrupt)
	}
	var records []Batch
	if err := strictUnmarshal(file.Records, &records); err != nil {
		return nil, fmt.Errorf("%w: %v", ErrCorrupt, err)
	}
	p := NewPanel()
	byNode := map[string][]Batch{}
	for _, b := range records {
		byNode[b.Node] = append(byNode[b.Node], b)
	}
	for node, batches := range byNode {
		ack, err := p.Ingest(batches)
		if err != nil || ack != uint64(len(batches)) {
			return nil, fmt.Errorf("%w: panel records of %s do not replay (%d, %v)", ErrCorrupt, node, ack, err)
		}
	}
	return p, nil
}
