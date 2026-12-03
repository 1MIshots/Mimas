//go:build race

package server

// raceDetector: the race detector multiplies the memory of the server (see
// floodPeakBound).
const raceDetector = true
