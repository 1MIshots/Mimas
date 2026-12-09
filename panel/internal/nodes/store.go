// Package nodes keeps nodes, their one-time enrollment tokens and their
// certificates (ADR-0019, MIM-NODE-001). A node certificate is accepted only
// while the database says it is the node's current, unrevoked, unexpired one,
// and this is checked on every use, not only at the TLS handshake.
package nodes

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"crypto/x509"
	"encoding/base64"
	"errors"
	"fmt"
	"regexp"
	"strings"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
	"github.com/jackc/pgx/v5/pgxpool"

	"github.com/1mishots/mimas/panel/internal/audit"
	"github.com/1mishots/mimas/panel/internal/pki"
	"github.com/1mishots/mimas/panel/internal/recovery"
)

const (
	tokenPrefix       = "mimas_enroll_"
	tokenBytes        = 32
	maxTokenTTL       = 24 * time.Hour
	certificateTTL    = 90 * 24 * time.Hour
	onlineWindow      = 30 * time.Second
	maxAgentVersionSz = 64
)

var (
	ErrInvalid      = errors.New("invalid node request")
	ErrExists       = errors.New("a node with this name already exists")
	ErrNotFound     = errors.New("node not found")
	ErrInvalidToken = errors.New("enrollment token is invalid, used or expired")
	ErrInvalidCSR   = errors.New("certificate request is invalid")
	ErrUnauthorized = errors.New("node certificate is not the current one, revoked or expired")
	// ErrEpochAhead: the node reports a control epoch above the panel's; the
	// panel may have been restored from an old copy (ADR-0014). Nothing is
	// handed out.
	ErrEpochAhead = errors.New("the node is at a higher control epoch than the panel")
	// ErrEpochBehind: the node is below the panel's epoch and needs an
	// EpochAdvance signed with the offline recovery key (not part of A1).
	ErrEpochBehind = errors.New("the node is at a lower control epoch than the panel")
)

var (
	namePattern = regexp.MustCompile(`^[a-z0-9][a-z0-9-]{0,62}$`)
	uuidPattern = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)
)

// Node is a registered node.
type Node struct {
	ID              string
	Name            string
	CreatedAt       time.Time
	LastSeenAt      *time.Time
	Online          bool
	AgentVersion    string
	ProtocolVersion int
	Certificate     *Certificate
}

// Certificate describes a node's current certificate.
type Certificate struct {
	Serial   string
	IssuedAt time.Time
	NotAfter time.Time
}

// Store keeps nodes in PostgreSQL and signs certificates with the panel CA.
type Store struct {
	pool *pgxpool.Pool
	ca   *pki.CA
	// afterSign, set only by tests, runs between signing a CSR and the
	// transaction that spends the token.
	afterSign func()
}

// New returns a store.
func New(pool *pgxpool.Pool, ca *pki.CA) *Store { return &Store{pool: pool, ca: ca} }

// CAFingerprint is the fingerprint a node pins at installation.
func (s *Store) CAFingerprint() string { return s.ca.Fingerprint() }

func interval(d time.Duration) string { return fmt.Sprintf("%d milliseconds", d.Milliseconds()) }

func digest(token string) []byte {
	sum := sha256.Sum256([]byte(token))
	return sum[:]
}

// validToken checks the exact shape before any database lookup.
func validToken(token string) bool {
	body, found := strings.CutPrefix(token, tokenPrefix)
	if !found {
		return false
	}
	raw, err := base64.RawURLEncoding.Strict().DecodeString(body)
	return err == nil && len(raw) == tokenBytes
}

// CreateNode registers a node by name.
func (s *Store) CreateNode(ctx context.Context, name string) (Node, error) {
	if !namePattern.MatchString(name) {
		return Node{}, fmt.Errorf("%w: name must be 1-63 characters: a-z, 0-9, '-', starting with a letter or digit", ErrInvalid)
	}
	n := Node{Name: name}
	err := pgx.BeginFunc(ctx, s.pool, func(tx pgx.Tx) error {
		if err := tx.QueryRow(ctx, `INSERT INTO mimas.nodes (name) VALUES ($1) RETURNING id, created_at`, name).Scan(&n.ID, &n.CreatedAt); err != nil {
			return err
		}
		return audit.Record(ctx, tx, audit.Event{Action: "node.create", TargetKind: "node", TargetID: n.ID, Details: map[string]any{"name": name}})
	})
	var pg *pgconn.PgError
	if errors.As(err, &pg) && pg.Code == "23505" {
		return Node{}, ErrExists
	}
	return n, err
}

// List returns all nodes with their online state and current certificate.
// List returns at most limit nodes after the name after (from the start
// when empty), in name order.
func (s *Store) List(ctx context.Context, after string, limit int) ([]Node, error) {
	if after != "" && !namePattern.MatchString(after) {
		return nil, fmt.Errorf("%w: after must be a node name", ErrInvalid)
	}
	rows, err := s.pool.Query(ctx, `SELECT n.id, n.name, n.created_at, n.last_seen_at,
			coalesce(n.last_seen_at > now() - $1::interval, false), coalesce(n.agent_version, ''), coalesce(n.protocol_version, 0),
			c.serial, c.issued_at, c.not_after
		FROM mimas.nodes n LEFT JOIN mimas.node_certificates c ON c.node_id = n.id AND c.revoked_at IS NULL
		WHERE $2 = '' OR n.name > $2 ORDER BY n.name LIMIT $3`, interval(onlineWindow), after, limit)
	if err != nil {
		return nil, err
	}
	return pgx.CollectRows(rows, func(row pgx.CollectableRow) (Node, error) {
		var n Node
		var serial *string
		var issued, notAfter *time.Time
		err := row.Scan(&n.ID, &n.Name, &n.CreatedAt, &n.LastSeenAt, &n.Online, &n.AgentVersion, &n.ProtocolVersion, &serial, &issued, &notAfter)
		if serial != nil {
			n.Certificate = &Certificate{Serial: *serial, IssuedAt: *issued, NotAfter: *notAfter}
		}
		return n, err
	})
}

// IssueEnrollmentToken creates a one-time token for one node.
func (s *Store) IssueEnrollmentToken(ctx context.Context, nodeID string, ttl time.Duration) (string, time.Time, error) {
	if ttl <= 0 || ttl > maxTokenTTL {
		return "", time.Time{}, fmt.Errorf("%w: token lifetime must be positive and at most %s", ErrInvalid, maxTokenTTL)
	}
	if !uuidPattern.MatchString(nodeID) {
		return "", time.Time{}, ErrNotFound
	}
	raw := make([]byte, tokenBytes)
	if _, err := rand.Read(raw); err != nil {
		return "", time.Time{}, err
	}
	token := tokenPrefix + base64.RawURLEncoding.EncodeToString(raw)
	var expires time.Time
	err := pgx.BeginFunc(ctx, s.pool, func(tx pgx.Tx) error {
		if err := tx.QueryRow(ctx, `INSERT INTO mimas.node_enrollment_tokens (node_id, token_hash, expires_at)
			SELECT id, $2, now() + $3::interval FROM mimas.nodes WHERE id = $1 RETURNING expires_at`,
			nodeID, digest(token), interval(ttl)).Scan(&expires); err != nil {
			return err
		}
		return audit.Record(ctx, tx, audit.Event{Action: "node.enrollment_token.issue", TargetKind: "node", TargetID: nodeID,
			Details: map[string]any{"expires_at": expires.UTC()}})
	})
	if errors.Is(err, pgx.ErrNoRows) {
		return "", time.Time{}, ErrNotFound
	}
	if err != nil {
		return "", time.Time{}, err
	}
	return token, expires, nil
}

// Enroll signs the node's CSR for the node the token belongs to. The token
// is spent, the previous certificate revoked and the new one recorded in one
// transaction; a bad CSR does not spend the token.
func (s *Store) Enroll(ctx context.Context, token string, csrDER []byte) (*x509.Certificate, error) {
	if !validToken(token) {
		return nil, ErrInvalidToken
	}
	var nodeID string
	err := s.pool.QueryRow(ctx, `SELECT node_id FROM mimas.node_enrollment_tokens
		WHERE token_hash = $1 AND used_at IS NULL AND expires_at > now()`, digest(token)).Scan(&nodeID)
	if errors.Is(err, pgx.ErrNoRows) {
		return nil, ErrInvalidToken
	}
	if err != nil {
		return nil, err
	}
	cert, err := s.ca.SignNodeCSR(csrDER, nodeID, time.Now(), certificateTTL)
	if err != nil {
		return nil, fmt.Errorf("%w: %v", ErrInvalidCSR, err)
	}
	if s.afterSign != nil {
		s.afterSign()
	}
	certDigest := sha256.Sum256(cert.Raw)
	err = pgx.BeginFunc(ctx, s.pool, func(tx pgx.Tx) error {
		// ADR-0024 п. 3: no node is enrolled in recovery mode; the token
		// stays unspent.
		if err := recovery.Refuse(ctx, tx); err != nil {
			return err
		}
		// Lock the token row first, then check and spend it in a second
		// statement with the real clock: now() is the transaction start, and
		// a condition checked before a lock wait is not re-checked when the
		// other transaction leaves the row unchanged (Codex review, PR #24).
		var tokenID string
		err := tx.QueryRow(ctx, `SELECT id FROM mimas.node_enrollment_tokens WHERE token_hash = $1 AND node_id = $2 FOR UPDATE`,
			digest(token), nodeID).Scan(&tokenID)
		if errors.Is(err, pgx.ErrNoRows) {
			return ErrInvalidToken
		}
		if err != nil {
			return err
		}
		err = tx.QueryRow(ctx, `UPDATE mimas.node_enrollment_tokens SET used_at = clock_timestamp()
			WHERE id = $1 AND used_at IS NULL AND expires_at > clock_timestamp() RETURNING id`, tokenID).Scan(&tokenID)
		if errors.Is(err, pgx.ErrNoRows) {
			return ErrInvalidToken
		}
		if err != nil {
			return err
		}
		if _, err := tx.Exec(ctx, `UPDATE mimas.node_certificates SET revoked_at = now()
			WHERE node_id = $1 AND revoked_at IS NULL`, nodeID); err != nil {
			return err
		}
		_, err = tx.Exec(ctx, `INSERT INTO mimas.node_certificates (node_id, serial, cert_sha256, enrollment_token_id, not_after)
			VALUES ($1, $2, $3, $4, $5)`, nodeID, pki.Serial(cert), certDigest[:], tokenID, cert.NotAfter)
		if err != nil {
			return err
		}
		// The node starts at the panel's control epoch (ADR-0014).
		if _, err = tx.Exec(ctx, `UPDATE mimas.nodes SET control_epoch = (SELECT epoch FROM mimas.control_epoch) WHERE id = $1`, nodeID); err != nil {
			return err
		}
		return audit.Record(ctx, tx, audit.Event{Action: "node.enroll", TargetKind: "node", TargetID: nodeID,
			Details: map[string]any{"serial": pki.Serial(cert), "not_after": cert.NotAfter.UTC()}, Actor: &audit.Actor{Kind: audit.ActorNode, ID: nodeID}})
	})
	if err != nil {
		return nil, err
	}
	return cert, nil
}

// Authorize returns the node of a verified client certificate if it is the
// node's current certificate: same serial, not revoked, not expired.
func (s *Store) Authorize(ctx context.Context, cert *x509.Certificate) (string, error) {
	nodeID, err := pki.NodeIDFromCert(cert)
	if err != nil {
		return "", ErrUnauthorized
	}
	var current bool
	if err := s.pool.QueryRow(ctx, `SELECT EXISTS (SELECT 1 FROM mimas.node_certificates
		WHERE node_id = $1 AND serial = $2 AND revoked_at IS NULL AND not_after > now())`,
		nodeID, pki.Serial(cert)).Scan(&current); err != nil {
		return "", err
	}
	if !current {
		return "", ErrUnauthorized
	}
	return nodeID, nil
}

// RevokeCertificate revokes the node's current certificate at once.
// Guard re-checks, inside a transaction that changes something on a node's
// behalf, that cert is still the node's current certificate. It locks the
// certificate row (FOR SHARE): a revocation that committed earlier is seen,
// one in progress is waited for and then seen, and one that starts later
// waits until the change commits. Codex review of PR #26: a check made
// before the change left a window in which a revoked node's message was
// still applied.
//
// Expiry is checked by a separate statement after the lock is held (Codex
// review of PR #27): PostgreSQL re-evaluates the WHERE of a locking read
// only when the awaited row was updated, so a time condition there could be
// judged before a wait on a row that was merely locked.
//
// Guard also serves a node only at the panel's control epoch (ADR-0014):
// a node that reported another epoch gets ErrEpochAhead or ErrEpochBehind.
func (s *Store) Guard(cert *x509.Certificate) Guard {
	current := s.certificateGuard(cert)
	return func(ctx context.Context, tx pgx.Tx) error {
		if err := current(ctx, tx); err != nil {
			return err
		}
		nodeID, _ := pki.NodeIDFromCert(cert)
		var node, panel int64
		if err := tx.QueryRow(ctx, `SELECT n.control_epoch, e.epoch FROM mimas.nodes n CROSS JOIN mimas.control_epoch e
			WHERE n.id = $1`, nodeID).Scan(&node, &panel); err != nil {
			return err
		}
		return compareEpochs(node, panel)
	}
}

// PendingAdvance returns the signed EpochAdvance accepted for the current
// restore while the panel is in phase 2 of recovery mode, or "": a node
// behind the panel gets it with the refusal (ADR-0024 п. 4, A2 step 9д).
func (s *Store) PendingAdvance(ctx context.Context) (string, error) {
	return recovery.PendingAdvance(ctx, s.pool)
}

func compareEpochs(node, panel int64) error {
	switch {
	case node > panel:
		return fmt.Errorf("%w: node %d, panel %d", ErrEpochAhead, node, panel)
	case node < panel:
		return fmt.Errorf("%w: node %d, panel %d", ErrEpochBehind, node, panel)
	}
	return nil
}

// certificateGuard checks only that cert is the node's current certificate.
func (s *Store) certificateGuard(cert *x509.Certificate) Guard {
	return func(ctx context.Context, tx pgx.Tx) error {
		nodeID, err := pki.NodeIDFromCert(cert)
		if err != nil {
			return ErrUnauthorized
		}
		var notAfter time.Time
		err = tx.QueryRow(ctx, `SELECT not_after FROM mimas.node_certificates
			WHERE node_id = $1 AND serial = $2 AND revoked_at IS NULL FOR SHARE`,
			nodeID, pki.Serial(cert)).Scan(&notAfter)
		if errors.Is(err, pgx.ErrNoRows) {
			return ErrUnauthorized
		}
		if err != nil {
			return err
		}
		var current bool
		if err := tx.QueryRow(ctx, `SELECT $1::timestamptz > clock_timestamp()`, notAfter).Scan(&current); err != nil {
			return err
		}
		if !current {
			return ErrUnauthorized
		}
		return nil
	}
}

// Guard is a check run first inside a transaction; nil checks nothing.
type Guard = func(ctx context.Context, tx pgx.Tx) error

func (s *Store) RevokeCertificate(ctx context.Context, nodeID string) error {
	if !uuidPattern.MatchString(nodeID) {
		return ErrNotFound
	}
	var exists bool
	if err := s.pool.QueryRow(ctx, `SELECT EXISTS (SELECT 1 FROM mimas.nodes WHERE id = $1)`, nodeID).Scan(&exists); err != nil {
		return err
	}
	if !exists {
		return ErrNotFound
	}
	return pgx.BeginFunc(ctx, s.pool, func(tx pgx.Tx) error {
		tag, err := tx.Exec(ctx, `UPDATE mimas.node_certificates SET revoked_at = now() WHERE node_id = $1 AND revoked_at IS NULL`, nodeID)
		if err != nil || tag.RowsAffected() == 0 {
			return err
		}
		return audit.Record(ctx, tx, audit.Event{Action: "node.certificate.revoke", TargetKind: "node", TargetID: nodeID})
	})
}

// Heartbeat records that an authorized node is alive.
func (s *Store) Heartbeat(ctx context.Context, nodeID, agentVersion string, protocolVersion int) error {
	return s.HeartbeatAs(ctx, nil, nodeID, agentVersion, protocolVersion)
}

// HeartbeatAs is Heartbeat with guard run first in the same transaction.
func (s *Store) HeartbeatAs(ctx context.Context, guard Guard, nodeID, agentVersion string, protocolVersion int) error {
	if agentVersion == "" || len(agentVersion) > maxAgentVersionSz || protocolVersion < 1 {
		return fmt.Errorf("%w: agent_version must be 1-%d bytes and protocol_version positive", ErrInvalid, maxAgentVersionSz)
	}
	return pgx.BeginFunc(ctx, s.pool, func(tx pgx.Tx) error {
		if guard != nil {
			if err := guard(ctx, tx); err != nil {
				return err
			}
		}
		tag, err := tx.Exec(ctx, `UPDATE mimas.nodes SET last_seen_at = now(), agent_version = $2, protocol_version = $3 WHERE id = $1`,
			nodeID, agentVersion, protocolVersion)
		if err != nil {
			return err
		}
		if tag.RowsAffected() == 0 {
			return ErrNotFound
		}
		return nil
	})
}

// Epoch returns the panel's control epoch.
func (s *Store) Epoch(ctx context.Context) (int64, error) {
	var epoch int64
	err := s.pool.QueryRow(ctx, `SELECT epoch FROM mimas.control_epoch`).Scan(&epoch)
	return epoch, err
}

// Hello records a node's hello in one transaction, with its certificate
// checked in it: the control epoch the node reports (ADR-0014) and its
// agent and protocol versions. Another epoch than the panel's is recorded
// too, so that every later request of the node is refused until the epochs
// agree; it is returned as ErrEpochAhead or ErrEpochBehind with the
// panel's epoch. One transaction: a revocation cannot commit between the
// epoch and the heartbeat (a separate heartbeat would need its own check).
//
// evidence, when the node sends it, is recorded in the same transaction in
// recovery mode (ADR-0024 п. 3), also at another epoch than the panel's:
// that is exactly what a restored panel needs to learn.
func (s *Store) Hello(ctx context.Context, cert *x509.Certificate, epoch int64, agentVersion string, protocolVersion int,
	evidence *recovery.Evidence) (int64, error) {
	switch {
	case epoch < 1:
		return 0, fmt.Errorf("%w: control_epoch must be positive", ErrInvalid)
	case agentVersion == "" || len(agentVersion) > maxAgentVersionSz || protocolVersion < 1:
		return 0, fmt.Errorf("%w: agent_version must be 1-%d bytes and protocol_version positive", ErrInvalid, maxAgentVersionSz)
	}
	if evidence != nil {
		if err := evidence.Validate(); err != nil {
			return 0, fmt.Errorf("%w: %v", ErrInvalid, err)
		}
	}
	nodeID, err := pki.NodeIDFromCert(cert)
	if err != nil {
		return 0, ErrUnauthorized
	}
	var panel int64
	err = pgx.BeginFunc(ctx, s.pool, func(tx pgx.Tx) error {
		if err := s.certificateGuard(cert)(ctx, tx); err != nil {
			return err
		}
		// FOR SHARE: an EpochAdvance (FOR UPDATE in its function) waits for
		// this hello and reads its evidence; a later hello sees the new
		// epoch (A2 step 9г).
		if err := tx.QueryRow(ctx, `SELECT epoch FROM mimas.control_epoch FOR SHARE`).Scan(&panel); err != nil {
			return err
		}
		if _, err := tx.Exec(ctx, `UPDATE mimas.nodes SET control_epoch = $2, last_seen_at = now(), agent_version = $3,
			protocol_version = $4 WHERE id = $1`, nodeID, epoch, agentVersion, protocolVersion); err != nil {
			return err
		}
		if evidence != nil {
			if err := recovery.RecordEvidence(ctx, tx, nodeID, epoch, *evidence); err != nil {
				return err
			}
		}
		if mismatch := compareEpochs(epoch, panel); mismatch != nil {
			// A node at another epoch: the panel may have been restored from
			// an old copy, or the node from an old disk (ADR-0014).
			return audit.Record(ctx, tx, audit.Event{Action: "node.epoch_mismatch", TargetKind: "node", TargetID: nodeID,
				Details: map[string]any{"node_epoch": epoch, "panel_epoch": panel}, Actor: &audit.Actor{Kind: audit.ActorNode, ID: nodeID}})
		}
		return nil
	})
	if err != nil {
		return 0, err
	}
	return panel, compareEpochs(epoch, panel)
}
