package backup

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"reflect"
	"sort"
	"sync"
	"time"
)

const queueLedgerName = "queue-state.json"
const queueLockName = "queue.lock"
const queueLedgerLimit = 16 * 1024 * 1024
const queueEntryLimit = 10000
const queueSnapshotLimit = 128
const queueSnapshotBytesLimit int64 = 100_000_000

var (
	ErrQueueConfiguration = errors.New("backup delivery queue configuration is invalid or unsupported")
	ErrQueueDisabled      = errors.New("backup delivery queue is disabled")
	ErrQueueClosed        = errors.New("backup delivery queue is closed")
	ErrQueueStore         = errors.New("backup delivery queue storage is unavailable or invalid")
	ErrQueueBusy          = errors.New("backup delivery queue is already owned or activated")
	ErrQueueSource        = errors.New("backup delivery queue requires a verified snapshot")
	ErrQueueConflict      = errors.New("backup delivery queue metadata conflicts with its recorded generation")
	ErrQueueCapacity      = errors.New("backup delivery queue capacity is reached")
	ErrQueueCanceled      = errors.New("backup delivery queue operation was cancelled")
)

type QueueStatus string

const (
	QueuePending      QueueStatus = "pending"
	QueueSending      QueueStatus = "sending"
	QueueDelivered    QueueStatus = "delivered"
	QueueMetadataOnly QueueStatus = "metadata_only"
	QueueFailed       QueueStatus = "failed"
	QueueSuspended    QueueStatus = "suspended"
)

// QueueEntry contains only neutral archive metadata and safe outcome codes.
// Attempts includes claims persisted before a send, even if its result was lost.
type QueueEntry struct {
	Metadata      DeliveryMetadata `json:"metadata"`
	Status        QueueStatus      `json:"status"`
	Attempts      int              `json:"attempts"`
	NextAttemptAt time.Time        `json:"next_attempt_at"`
	LastAttemptAt time.Time        `json:"last_attempt_at"`
	Outcome       string           `json:"outcome"`
	MessageID     int64            `json:"message_id"`
	Exhausted     bool             `json:"exhausted"`
}

// QueuePolicy bounds attempts and exponential backoff. A server Retry-After
// can exceed MaxDelay: it is a minimum wait, not a suggestion to cap down.
type QueuePolicy struct {
	MaxAttempts int
	BaseDelay   time.Duration
	MaxDelay    time.Duration
}

// QueueSender must not call back into this queue. Calls are serialized with
// activation, disable and close, so the destination cannot change mid-flight.
type QueueSender interface {
	Deliver(context.Context, PreparedDelivery) (TelegramReceipt, error)
}

type queueLedger struct {
	Version       int          `json:"version"`
	Entries       []QueueEntry `json:"entries"`
	NextAllowedAt time.Time    `json:"next_allowed_at"`
}

// DeliveryQueue is an isolated, explicitly driven component, not a background
// worker. Durable state is separate from archive storage. Snapshots, tokens,
// paths, sender configuration and enabled state are NEVER persisted.
//
// Every Open is disabled. Pending and in-flight records from an old process
// become suspended. Activate cannot revive them: each requires an explicit
// Enqueue with a newly verified PreparedDelivery in this activation. Attempts
// and next eligible time survive reauthorization; terminal records never reset.
// Thus restoring this ledger cannot itself replay an old chat's delivery.
// Future application integration must authorize Activate and Enqueue afresh.
//
// The directory must be dedicated, owner-only, on a local filesystem with
// working advisory locks, atomic rename and fsync. Do not modify its files
// externally while open. Linux currently supports this durable backend; other
// platforms fail closed rather than silently providing weaker locking.
type DeliveryQueue struct {
	mu                     sync.Mutex
	root                   *os.Root
	lock                   *os.File
	directory              string
	directoryInfo          os.FileInfo
	nextAllowedAt          time.Time
	entries                map[string]QueueEntry
	snapshots              map[string]PreparedDelivery
	policy                 QueuePolicy
	sender                 QueueSender
	active, closed, broken bool
}

func (*DeliveryQueue) Format(s fmt.State, _ rune) {
	_, _ = io.WriteString(s, "[backup delivery queue redacted]")
}

// OpenDeliveryQueue acquires an exclusive lifetime lock. It never sends.
func OpenDeliveryQueue(directory string, policy QueuePolicy) (*DeliveryQueue, error) {
	if !queueBackendSupported || directory == "" || policy.MaxAttempts < 1 || policy.MaxAttempts > 10 || policy.BaseDelay <= 0 || policy.MaxDelay < policy.BaseDelay {
		return nil, ErrQueueConfiguration
	}
	if err := os.MkdirAll(directory, 0700); err != nil {
		return nil, ErrQueueStore
	}
	info, err := os.Lstat(directory)
	if err != nil || !info.IsDir() || (info.Mode().Perm()&0077 != 0 || info.Mode().Perm()&0700 != 0700) {
		return nil, ErrQueueStore
	}
	directory, err = filepath.Abs(directory)
	if err != nil {
		return nil, ErrQueueStore
	}
	root, err := os.OpenRoot(directory)
	if err != nil {
		return nil, ErrQueueStore
	}
	pinned, err := root.Stat(".")
	if err != nil || !os.SameFile(info, pinned) || !pinned.IsDir() || (pinned.Mode().Perm()&0077 != 0 || pinned.Mode().Perm()&0700 != 0700) {
		root.Close()
		return nil, ErrQueueStore
	}
	lock, err := lockDeliveryQueue(root)
	if err != nil {
		root.Close()
		return nil, err
	}
	q := &DeliveryQueue{root: root, lock: lock, directory: directory, directoryInfo: info, policy: policy, entries: make(map[string]QueueEntry), snapshots: make(map[string]PreparedDelivery)}
	if err := q.load(); err != nil {
		q.closeFiles()
		return nil, err
	}
	changed := false
	for key, e := range q.entries {
		if e.Status == QueuePending || e.Status == QueueSending {
			e.Status, e.Outcome = QueueSuspended, "restart"
			q.entries[key], changed = e, true
		}
	}
	if changed {
		if err := q.persist(q.entries); err != nil {
			q.closeFiles()
			return nil, err
		}
	}
	return q, nil
}

// Activate is a process-local gate, not administrator authentication. A caller
// must enforce that authorization. Replacing an active sender is forbidden.
func (q *DeliveryQueue) Activate(sender QueueSender) error {
	if q == nil {
		return ErrQueueClosed
	}
	q.mu.Lock()
	defer q.mu.Unlock()
	if err := q.available(); err != nil {
		return err
	}
	if sender == nil || nilQueueSender(sender) {
		return ErrQueueConfiguration
	}
	if q.active {
		return ErrQueueBusy
	}
	q.sender, q.active = sender, true
	return nil
}

// Disable waits for any current send and suspends all pending snapshots.
func (q *DeliveryQueue) Disable() error {
	if q == nil {
		return ErrQueueClosed
	}
	q.mu.Lock()
	defer q.mu.Unlock()
	if err := q.available(); err != nil {
		return err
	}
	return q.disable()
}

func (q *DeliveryQueue) disable() error {
	q.active, q.sender = false, nil
	q.snapshots = make(map[string]PreparedDelivery)
	next := q.copyEntries()
	changed := false
	for key, e := range next {
		if e.Status == QueuePending || e.Status == QueueSending {
			e.Status, e.Outcome = QueueSuspended, "disabled"
			next[key], changed = e, true
		}
	}
	if changed {
		return q.save(next)
	}
	return nil
}

// Enqueue accepts only a verified snapshot. SHA-256 deduplication is durable;
// terminal successes and failures cannot be reset by enqueuing again. A
// suspended entry may be explicitly reauthorized, with its old retry budget
// and deadline intact. Its metadata must match exactly.
func (q *DeliveryQueue) Enqueue(ctx context.Context, p PreparedDelivery) (QueueEntry, error) {
	if q == nil {
		return QueueEntry{}, ErrQueueClosed
	}
	q.mu.Lock()
	defer q.mu.Unlock()
	if err := q.available(); err != nil {
		return QueueEntry{}, err
	}
	if !q.active {
		return QueueEntry{}, ErrQueueDisabled
	}
	if ctx == nil {
		return QueueEntry{}, ErrQueueConfiguration
	}
	if ctx.Err() != nil {
		return QueueEntry{}, ErrQueueCanceled
	}
	if !validTelegramDelivery(p) {
		return QueueEntry{}, ErrQueueSource
	}
	key := p.metadata.SHA256
	e, exists := q.entries[key]
	if exists {
		if !sameQueueMetadata(e.Metadata, p.metadata) {
			return QueueEntry{}, ErrQueueConflict
		}
		if e.Status != QueueSuspended {
			return e, nil
		}
		if e.Attempts >= q.policy.MaxAttempts {
			e.Status, e.Outcome, e.Exhausted = QueueFailed, "exhausted", true
		} else {
			e.Status, e.Outcome = QueuePending, ""
		}
	} else {
		if len(q.entries) >= queueEntryLimit {
			return QueueEntry{}, ErrQueueCapacity
		}
		e = QueueEntry{Metadata: p.metadata, Status: QueuePending}
	}
	if e.Status == QueuePending && !q.hasCapacity(p) {
		return QueueEntry{}, ErrQueueCapacity
	}
	next := q.copyEntries()
	next[key] = e
	if err := q.save(next); err != nil {
		return QueueEntry{}, err
	}
	if e.Status == QueuePending {
		q.snapshots[key] = p
	}
	return e, nil
}

// RunDue attempts each currently eligible generation at most once. now is an
// explicit clock sample for deterministic scheduling. Monotonic time spent in
// Deliver is added before the wait, so a slow attempt cannot consume Retry-After.
// This call owns the lock until the sender returns; senders must respect ctx.
func (q *DeliveryQueue) RunDue(ctx context.Context, now time.Time) ([]QueueEntry, error) {
	if q == nil {
		return nil, ErrQueueClosed
	}
	runStarted := time.Now()
	q.mu.Lock()
	defer q.mu.Unlock()
	if err := q.available(); err != nil {
		return nil, err
	}
	if !q.active {
		return nil, ErrQueueDisabled
	}
	if ctx == nil || now.IsZero() || now.Year() < 1 || now.Year() > 9999 {
		return nil, ErrQueueConfiguration
	}
	now = now.UTC()
	if ctx.Err() != nil {
		return nil, ErrQueueCanceled
	}
	if now.Before(q.nextAllowedAt) {
		return nil, nil
	}
	var done []QueueEntry
	for _, key := range q.keys() {
		if ctx.Err() != nil {
			return done, ErrQueueCanceled
		}
		e := q.entries[key]
		if e.Status != QueuePending || !e.NextAttemptAt.IsZero() && now.Before(e.NextAttemptAt) {
			continue
		}
		p, ok := q.snapshots[key]
		if !ok || !validTelegramDelivery(p) {
			return done, ErrQueueSource
		}
		if e.Attempts >= q.policy.MaxAttempts {
			e.Status, e.Outcome, e.Exhausted = QueueFailed, "exhausted", true
			next := q.copyEntries()
			next[key] = e
			if err := q.save(next); err != nil {
				return done, err
			}
			delete(q.snapshots, key)
			done = append(done, e)
			continue
		}
		// Commit the attempt claim before any possibly irreversible send. On write
		// failure no call is made. On post-send failure this claim remains durable.
		e.Status, e.Outcome = QueueSending, ""
		e.Attempts++
		e.LastAttemptAt = now
		e.NextAttemptAt = time.Time{}
		next := q.copyEntries()
		next[key] = e
		if err := q.save(next); err != nil {
			return done, err
		}
		receipt, sendErr := q.sender.Deliver(ctx, p)
		elapsed := time.Since(runStarted)
		if elapsed < 0 {
			elapsed = 0
		}
		e = q.entries[key]
		if sendErr == nil && (receipt.MessageID <= 0 || receipt.Mode != e.Metadata.Mode) {
			sendErr = &TelegramError{Kind: "response", Retryable: true}
		}
		if sendErr == nil {
			e.Status, e.MessageID, e.Outcome = QueueDelivered, receipt.MessageID, "delivered"
			if receipt.Mode == DeliveryMetadataOnly {
				e.Status, e.Outcome = QueueMetadataOnly, "metadata_only"
			}
		} else {
			outcome, retry, minimum := queueFailure(sendErr)
			e.Outcome, e.MessageID = outcome, 0
			if retry && e.Attempts < q.policy.MaxAttempts {
				delay := q.backoff(e.Attempts)
				if minimum > delay {
					delay = minimum
				}
				e.Status = QueuePending
				e.NextAttemptAt = now.Add(elapsed).Add(delay)
			} else {
				e.Status = QueueFailed
				e.Exhausted = retry && e.Attempts >= q.policy.MaxAttempts
			}
			if outcome == "rate_limited" {
				wait := q.backoff(e.Attempts)
				if minimum > wait {
					wait = minimum
				}
				q.nextAllowedAt = now.Add(elapsed).Add(wait)
			}
		}
		next = q.copyEntries()
		next[key] = e
		if err := q.save(next); err != nil {
			return done, err
		}
		if e.Status != QueuePending {
			delete(q.snapshots, key)
		}
		done = append(done, e)
		if e.Outcome == "rate_limited" {
			break
		}
	}
	return done, nil
}

func (q *DeliveryQueue) Entries() []QueueEntry {
	if q == nil {
		return nil
	}
	q.mu.Lock()
	defer q.mu.Unlock()
	entries := make([]QueueEntry, 0, len(q.entries))
	for _, key := range q.keys() {
		entries = append(entries, q.entries[key])
	}
	return entries
}

func (q *DeliveryQueue) Close() error {
	if q == nil {
		return nil
	}
	q.mu.Lock()
	defer q.mu.Unlock()
	if q.closed {
		return nil
	}
	var err error
	if !q.broken {
		err = q.disable()
	}
	q.active, q.closed, q.sender = false, true, nil
	q.snapshots = nil
	if closeErr := q.closeFiles(); err == nil {
		err = closeErr
	}
	return err
}

func (q *DeliveryQueue) available() error {
	if q.closed || q.root == nil {
		return ErrQueueClosed
	}
	if q.broken {
		return ErrQueueStore
	}
	return nil
}

func (q *DeliveryQueue) keys() []string {
	keys := make([]string, 0, len(q.entries))
	for key := range q.entries {
		keys = append(keys, key)
	}
	sort.Strings(keys)
	return keys
}
func (q *DeliveryQueue) copyEntries() map[string]QueueEntry {
	result := make(map[string]QueueEntry, len(q.entries))
	for key, e := range q.entries {
		result[key] = e
	}
	return result
}
func sameQueueMetadata(a, b DeliveryMetadata) bool {
	return a.Name == b.Name && a.Size == b.Size && a.SHA256 == b.SHA256 && a.Mode == b.Mode && a.CreatedAt.Equal(b.CreatedAt)
}
func (q *DeliveryQueue) backoff(attempts int) time.Duration {
	wait := q.policy.BaseDelay
	for i := 1; i < attempts && wait < q.policy.MaxDelay; i++ {
		if wait > q.policy.MaxDelay/2 {
			return q.policy.MaxDelay
		}
		wait *= 2
	}
	if wait > q.policy.MaxDelay {
		wait = q.policy.MaxDelay
	}
	return wait
}
func queueFailure(err error) (string, bool, time.Duration) {
	var failure *TelegramError
	if !errors.As(err, &failure) || failure == nil {
		return "sender", false, 0
	}
	if failure.Kind == "rejected" && (failure.StatusCode == 401 || failure.StatusCode == 403) {
		return "configuration", false, 0
	}
	switch failure.Kind {
	case "transport", "timeout", "response", "rate_limited", "rejected":
		retry := failure.Retryable
		if failure.RetryAfter < 0 {
			return failure.Kind, retry, 0
		}
		return failure.Kind, retry, failure.RetryAfter
	case "configuration", "source", "chat", "redirect", "migration", "cancelled":
		return failure.Kind, false, 0
	default:
		return "sender", false, 0
	}
}

func (q *DeliveryQueue) save(entries map[string]QueueEntry) error {
	if err := q.persist(entries); err != nil {
		q.active, q.broken, q.sender = false, true, nil
		q.snapshots = make(map[string]PreparedDelivery)
		return ErrQueueStore
	}
	q.entries = entries
	return nil
}

func (q *DeliveryQueue) persist(entries map[string]QueueEntry) error {
	if !q.storageIdentity() {
		return ErrQueueStore
	}
	ledger := queueLedger{Version: 1, Entries: make([]QueueEntry, 0, len(entries)), NextAllowedAt: q.nextAllowedAt}
	keys := make([]string, 0, len(entries))
	for key := range entries {
		keys = append(keys, key)
	}
	sort.Strings(keys)
	for _, key := range keys {
		ledger.Entries = append(ledger.Entries, entries[key])
	}
	data, err := json.Marshal(ledger)
	if err != nil || len(data) > queueLedgerLimit {
		return ErrQueueStore
	}
	var id [16]byte
	if _, err = rand.Read(id[:]); err != nil {
		return ErrQueueStore
	}
	name := ".queue-" + hex.EncodeToString(id[:]) + ".tmp"
	f, err := q.root.OpenFile(name, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0600)
	if err != nil {
		return ErrQueueStore
	}
	defer q.root.Remove(name)
	n, writeErr := f.Write(data)
	if writeErr == nil && n != len(data) {
		writeErr = io.ErrShortWrite
	}
	if writeErr == nil {
		writeErr = f.Sync()
	}
	closeErr := f.Close()
	if writeErr != nil || closeErr != nil {
		return ErrQueueStore
	}
	if err = q.root.Rename(name, queueLedgerName); err != nil {
		return ErrQueueStore
	}
	dir, err := q.root.Open(".")
	if err != nil {
		return ErrQueueStore
	}
	syncErr := dir.Sync()
	closeErr = dir.Close()
	if syncErr != nil || closeErr != nil || !q.storageIdentity() {
		return ErrQueueStore
	}
	return nil
}

func (q *DeliveryQueue) load() error {
	f, err := openQueueLedger(q.root)
	if errors.Is(err, os.ErrNotExist) {
		return nil
	}
	if err != nil {
		return ErrQueueStore
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil || !info.Mode().IsRegular() || info.Mode().Perm()&0077 != 0 || info.Mode().Perm()&0600 != 0600 || info.Size() > queueLedgerLimit {
		return ErrQueueStore
	}
	dec := json.NewDecoder(io.LimitReader(f, queueLedgerLimit+1))
	dec.DisallowUnknownFields()
	var ledger queueLedger
	if err = dec.Decode(&ledger); err != nil || ledger.Version != 1 || len(ledger.Entries) > queueEntryLimit {
		return ErrQueueStore
	}
	var extra any
	if err = dec.Decode(&extra); err != io.EOF {
		return ErrQueueStore
	}
	q.nextAllowedAt = ledger.NextAllowedAt
	for _, e := range ledger.Entries {
		if !validQueueEntry(e) {
			return ErrQueueStore
		}
		key := e.Metadata.SHA256
		if _, exists := q.entries[key]; exists {
			return ErrQueueStore
		}
		q.entries[key] = e
	}
	return nil
}

func validQueueEntry(e QueueEntry) bool {
	m := e.Metadata
	if !generationPattern.MatchString(m.Name) || m.CreatedAt.IsZero() || m.Size <= 0 || m.Size > archiveMaxCiphertext || len(m.SHA256) != 64 || e.Attempts < 0 || e.Attempts > 10 {
		return false
	}
	digest, err := hex.DecodeString(m.SHA256)
	if err != nil || hex.EncodeToString(digest) != m.SHA256 {
		return false
	}
	if m.Mode == DeliveryArchive {
		if m.Size > DeliveryMaxBytes {
			return false
		}
	} else if m.Mode != DeliveryMetadataOnly || m.Size <= DeliveryMaxBytes {
		return false
	}
	switch e.Status {
	case QueuePending, QueueSending, QueueSuspended, QueueFailed:
		if e.MessageID != 0 {
			return false
		}
	case QueueDelivered:
		if e.MessageID <= 0 || m.Mode != DeliveryArchive {
			return false
		}
	case QueueMetadataOnly:
		if e.MessageID <= 0 || m.Mode != DeliveryMetadataOnly {
			return false
		}
	default:
		return false
	}
	if e.Exhausted && (e.Status != QueueFailed || e.Attempts == 0) {
		return false
	}
	switch e.Outcome {
	case "", "restart", "disabled", "exhausted", "sender", "transport", "timeout", "response", "rate_limited", "rejected", "configuration", "source", "chat", "redirect", "migration", "cancelled", "delivered", "metadata_only":
	default:
		return false
	}
	return true
}

func (q *DeliveryQueue) closeFiles() error {
	var failure bool
	if q.lock != nil {
		if err := q.lock.Close(); err != nil {
			failure = true
		}
		q.lock = nil
	}
	if q.root != nil {
		if err := q.root.Close(); err != nil {
			failure = true
		}
		q.root = nil
	}
	if failure {
		return ErrQueueStore
	}
	return nil
}

func nilQueueSender(sender QueueSender) bool {
	v := reflect.ValueOf(sender)
	switch v.Kind() {
	case reflect.Chan, reflect.Func, reflect.Interface, reflect.Map, reflect.Pointer, reflect.Slice:
		return v.IsNil()
	}
	return false
}
func (q *DeliveryQueue) hasCapacity(p PreparedDelivery) bool {
	if len(q.snapshots) >= queueSnapshotLimit {
		return false
	}
	used := int64(len(p.ciphertext))
	for _, snapshot := range q.snapshots {
		used += int64(len(snapshot.ciphertext))
	}
	return used <= queueSnapshotBytesLimit
}
func (q *DeliveryQueue) storageIdentity() bool {
	info, err := os.Lstat(q.directory)
	if err != nil || !info.IsDir() || (info.Mode().Perm()&0077 != 0 || info.Mode().Perm()&0700 != 0700) || !os.SameFile(q.directoryInfo, info) {
		return false
	}
	lockInfo, err := q.lock.Stat()
	if err != nil {
		return false
	}
	named, err := q.root.Lstat(queueLockName)
	return err == nil && named.Mode().IsRegular() && named.Mode().Perm()&0077 == 0 && os.SameFile(lockInfo, named)
}
