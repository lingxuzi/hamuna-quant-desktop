// 简易压测：固定并发数打指定 URL，统计 QPS/延迟分位。
// 用法：go run ./stress -url 'http://127.0.0.1:3020/v1/daily?start=2026-11-25&end=2026-11-25' -c 200 -d 10s
package main

import (
	"flag"
	"fmt"
	"io"
	"net/http"
	"sort"
	"sync"
	"sync/atomic"
	"time"
)

func main() {
	url := flag.String("url", "http://127.0.0.1:3020/healthz", "目标 URL")
	conc := flag.Int("c", 100, "并发数")
	dur := flag.Duration("d", 10*time.Second, "时长")
	flag.Parse()

	tr := &http.Transport{MaxIdleConnsPerHost: *conc * 2, DisableCompression: true}
	client := &http.Client{Transport: tr, Timeout: 30 * time.Second}

	var ok, fail atomic.Int64
	var mu sync.Mutex
	lat := make([]time.Duration, 0, 1<<20)

	deadline := time.Now().Add(*dur)
	var wg sync.WaitGroup
	for i := 0; i < *conc; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			local := make([]time.Duration, 0, 8192)
			for time.Now().Before(deadline) {
				t0 := time.Now()
				resp, err := client.Get(*url)
				if err != nil {
					fail.Add(1)
					continue
				}
				n, _ := io.Copy(io.Discard, resp.Body)
				resp.Body.Close()
				d := time.Since(t0)
				if resp.StatusCode != 200 || n == 0 {
					fail.Add(1)
					continue
				}
				ok.Add(1)
				local = append(local, d)
			}
			mu.Lock()
			lat = append(lat, local...)
			mu.Unlock()
		}()
	}
	wg.Wait()

	sort.Slice(lat, func(i, j int) bool { return lat[i] < lat[j] })
	pct := func(p float64) time.Duration {
		if len(lat) == 0 {
			return 0
		}
		i := int(float64(len(lat)-1) * p)
		return lat[i]
	}
	secs := dur.Seconds()
	fmt.Printf("并发=%d 时长=%v\n", *conc, *dur)
	fmt.Printf("成功=%d 失败=%d QPS=%.0f\n", ok.Load(), fail.Load(), float64(ok.Load())/secs)
	fmt.Printf("延迟 p50=%v p90=%v p99=%v max=%v\n",
		pct(0.5).Round(time.Microsecond), pct(0.9).Round(time.Microsecond),
		pct(0.99).Round(time.Microsecond), pct(1).Round(time.Microsecond))
}
