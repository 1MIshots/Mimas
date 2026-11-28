//go:build !linux

package main

func hostMemory() uint64 { return 0 }
