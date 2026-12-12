package dispatcher

import (
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"strings"

	"github.com/pelletier/go-toml/v2"
)

const schemaVersionsFilename = "schema_versions.toml"

// SchemaVersions holds the shared analysis schema versions loaded from schema_versions.toml.
type SchemaVersions struct {
	AnalysisSchemaVersion  int    `toml:"analysis_schema_version"`
	HarmonicsSchemaVersion string `toml:"harmonics_schema_version"`
}

// Package-level SSOT values loaded at startup from schema_versions.toml.
var (
	AnalysisSchemaVersion          int
	RequiredHarmonicsSchemaVersion string
)

func init() {
	path, err := resolveSchemaVersionsPath()
	if err != nil {
		panic(fmt.Sprintf("failed to locate %s: %v", schemaVersionsFilename, err))
	}
	versions, err := LoadSchemaVersions(path)
	if err != nil {
		panic(fmt.Sprintf("failed to load %s (%s): %v", schemaVersionsFilename, path, err))
	}
	AnalysisSchemaVersion = versions.AnalysisSchemaVersion
	RequiredHarmonicsSchemaVersion = versions.HarmonicsSchemaVersion
}

// LoadSchemaVersions parses and validates schema_versions.toml from an explicit file path.
func LoadSchemaVersions(path string) (SchemaVersions, error) {
	raw, err := os.ReadFile(path)
	if err != nil {
		return SchemaVersions{}, fmt.Errorf("read %s: %w", path, err)
	}
	var versions SchemaVersions
	if err := toml.Unmarshal(raw, &versions); err != nil {
		return SchemaVersions{}, fmt.Errorf("parse %s: %w", path, err)
	}
	versions.HarmonicsSchemaVersion = strings.TrimSpace(versions.HarmonicsSchemaVersion)
	if versions.AnalysisSchemaVersion <= 0 {
		return SchemaVersions{}, fmt.Errorf("analysis_schema_version must be positive (got %d)", versions.AnalysisSchemaVersion)
	}
	if versions.HarmonicsSchemaVersion == "" {
		return SchemaVersions{}, fmt.Errorf("harmonics_schema_version must not be empty")
	}
	return versions, nil
}

func resolveSchemaVersionsPath() (string, error) {
	if envPath := strings.TrimSpace(os.Getenv("FLAC_SCHEMA_VERSIONS_PATH")); envPath != "" {
		if _, err := os.Stat(envPath); err == nil {
			return envPath, nil
		}
		return "", fmt.Errorf("FLAC_SCHEMA_VERSIONS_PATH=%q does not exist", envPath)
	}

	var startDirs []string
	if wd, err := os.Getwd(); err == nil && wd != "" {
		startDirs = append(startDirs, wd)
	}
	if exe, err := os.Executable(); err == nil && exe != "" {
		startDirs = append(startDirs, filepath.Dir(exe))
	}
	if _, srcFile, _, ok := runtime.Caller(0); ok && srcFile != "" {
		startDirs = append(startDirs, filepath.Dir(srcFile))
	}

	seen := make(map[string]struct{}, len(startDirs))
	for _, start := range startDirs {
		dir := filepath.Clean(start)
		for {
			if _, already := seen[dir]; already {
				break
			}
			seen[dir] = struct{}{}
			candidate := filepath.Join(dir, schemaVersionsFilename)
			if info, err := os.Stat(candidate); err == nil && !info.IsDir() {
				return candidate, nil
			}
			parent := filepath.Dir(dir)
			if parent == dir {
				break
			}
			dir = parent
		}
	}
	return "", fmt.Errorf("%s not found in current, executable, or source ancestor directories", schemaVersionsFilename)
}
