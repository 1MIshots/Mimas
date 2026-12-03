package accounting

import (
	"context"
	"path/filepath"
	"testing"
)

var identity = Identity{"00000000-0000-0000-0000-000000000001", 1}

const right = "00000000-0000-0000-0000-000000000002"

func TestReadingAndLastSeenSurviveReopen(t *testing.T) {
	ctx := context.Background()
	dir := filepath.Join(t.TempDir(), "state")
	s, err := Create(ctx, dir, identity, 4)
	if err != nil {
		t.Fatal(err)
	}
	run, err := s.StartRun(ctx, []string{right})
	if err != nil {
		t.Fatal(err)
	}
	if err := s.Record(ctx, run, map[string]Counters{right: {10, 20}}); err != nil {
		t.Fatal(err)
	}
	s.Close()
	s, err = Open(ctx, dir, identity)
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	if err := s.Record(ctx, run, map[string]Counters{right: {13, 25}}); err != nil {
		t.Fatal(err)
	}
	d, err := s.Pending(ctx, 128)
	if err != nil || len(d.Batches) != 2 {
		t.Fatalf("%+v %v", d, err)
	}
	if d.Batches[0].Up != 10 || d.Batches[0].Down != 20 || d.Batches[1].Up != 3 || d.Batches[1].Down != 5 {
		t.Fatal(d.Batches)
	}
}

func TestAckDoesNotReuseSequenceAfterReopen(t *testing.T) {
	ctx := context.Background()
	dir := filepath.Join(t.TempDir(), "state")
	s, err := Create(ctx, dir, identity, 4)
	if err != nil {
		t.Fatal(err)
	}
	run, err := s.StartRun(ctx, []string{right})
	if err != nil {
		t.Fatal(err)
	}
	if err = s.Record(ctx, run, map[string]Counters{right: {2, 3}}); err != nil {
		t.Fatal(err)
	}
	d, err := s.Pending(ctx, 128)
	if err != nil {
		t.Fatal(err)
	}
	if err = s.Acknowledge(ctx, d, 1); err != nil {
		t.Fatal(err)
	}
	s.Close()
	s, err = Open(ctx, dir, identity)
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	if err = s.Record(ctx, run, map[string]Counters{right: {4, 7}}); err != nil {
		t.Fatal(err)
	}
	d, err = s.Pending(ctx, 128)
	if err != nil || len(d.Batches) != 1 || d.Batches[0].Seq != 2 || d.Batches[0].Up != 2 {
		t.Fatalf("%+v %v", d, err)
	}
}
