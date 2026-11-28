//go:build !linux

package main

import "time"

func processCPU() time.Duration { return 0 }
func processRSS() uint64        { return 0 }
