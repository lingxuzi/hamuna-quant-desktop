package store

import (
	"fmt"
	"os"
	"time"

	"github.com/parquet-go/parquet-go"
)

// ReadDynamicRows 读取列数不确定的表（财务），把每行转成 map[string]any。
// 用 schema 的叶子列逐个映射，DATE / TIMESTAMP 转成字符串，与 Python 侧的
// JSON 输出形状一致。
func ReadDynamicRows(path string) ([]map[string]any, error) {
	f, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil {
		return nil, err
	}
	pf, err := parquet.OpenFile(f, info.Size())
	if err != nil {
		return nil, err
	}

	leaves := pf.Schema().Fields()
	names := make([]string, len(leaves))
	for i, leaf := range leaves {
		names[i] = leaf.Name()
	}

	reader := parquet.NewReader(pf)
	defer reader.Close()

	out := make([]map[string]any, 0, pf.NumRows())
	buf := make([]parquet.Row, 256)
	for {
		n, err := reader.ReadRows(buf)
		for i := 0; i < n; i++ {
			row := buf[i]
			m := make(map[string]any, len(names))
			for col := 0; col < len(names) && col < len(row); col++ {
				m[names[col]] = decodeValue(pf.Schema(), names[col], row[col])
			}
			out = append(out, m)
		}
		if err != nil {
			break
		}
		if n == 0 {
			break
		}
	}
	return out, nil
}

// decodeValue 把 parquet 值按列类型转成 JSON 友好的 Go 值。
func decodeValue(schema *parquet.Schema, col string, v parquet.Value) any {
	if v.IsNull() {
		return nil
	}
	switch v.Kind() {
	case parquet.Boolean:
		return v.Boolean()
	case parquet.Int32:
		// 可能是 DATE（列名以 date 结尾，或已知的日期列）
		if isDateColumn(col) {
			return formatDays(v.Int32())
		}
		return int32(v.Int32())
	case parquet.Int64:
		if isTimestampColumn(col) {
			return formatMicrosValue(v.Int64())
		}
		return v.Int64()
	case parquet.Float, parquet.Double:
		return v.Double()
	case parquet.ByteArray:
		if isBinaryColumn(col) {
			return fmt.Sprintf("%x", v.ByteArray())
		}
		return string(v.ByteArray())
	}
	return v.String()
}

func isDateColumn(name string) bool {
	switch name {
	case "date", "trade_date", "as_of", "period_end", "announce_date", "listing_date":
		return true
	}
	return false
}

func isTimestampColumn(name string) bool {
	return name == "datetime" || name == "quote_ts"
}

func isBinaryColumn(name string) bool {
	return false // 当前无二进制列；保留钩子
}

func formatDays(days int32) string {
	return time.Unix(int64(days)*86400, 0).UTC().Format("2006-01-02")
}

func formatMicrosValue(us int64) string {
	return time.Unix(us/1_000_000, 0).UTC().Format("2006-01-02 15:04:05")
}
