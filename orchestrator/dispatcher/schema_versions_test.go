package dispatcher

import (
	"os"
	"path/filepath"
	"testing"
)

func TestLoadSchemaVersionsFromRepoSSOT(t *testing.T) {
	path, err := resolveSchemaVersionsPath()
	if err != nil {
		t.Fatalf("resolveSchemaVersionsPath failed: %v", err)
	}
	versions, err := LoadSchemaVersions(path)
	if err != nil {
		t.Fatalf("LoadSchemaVersions(%s) failed: %v", path, err)
	}
	if versions.AnalysisSchemaVersion != AnalysisSchemaVersion {
		t.Fatalf("AnalysisSchemaVersion mismatch: loaded=%d pkg=%d", versions.AnalysisSchemaVersion, AnalysisSchemaVersion)
	}
	if versions.HarmonicsSchemaVersion != RequiredHarmonicsSchemaVersion {
		t.Fatalf("HarmonicsSchemaVersion mismatch: loaded=%q pkg=%q", versions.HarmonicsSchemaVersion, RequiredHarmonicsSchemaVersion)
	}
}

func TestLoadSchemaVersionsValidation(t *testing.T) {
	tmp := t.TempDir()

	validPath := filepath.Join(tmp, "valid.toml")
	if err := os.WriteFile(validPath, []byte("analysis_schema_version = 7\nharmonics_schema_version = \"3.1\"\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	got, err := LoadSchemaVersions(validPath)
	if err != nil {
		t.Fatalf("valid file rejected: %v", err)
	}
	if got.AnalysisSchemaVersion != 7 || got.HarmonicsSchemaVersion != "3.1" {
		t.Fatalf("unexpected parsed versions: %+v", got)
	}

	for name, content := range map[string]string{
		"zero analysis version":  "analysis_schema_version = 0\nharmonics_schema_version = \"2.0\"\n",
		"empty harmonics":        "analysis_schema_version = 2\nharmonics_schema_version = \"\"\n",
		"malformed toml":         "analysis_schema_version = [unclosed",
	} {
		t.Run(name, func(t *testing.T) {
			p := filepath.Join(tmp, name+".toml")
			if err := os.WriteFile(p, []byte(content), 0o644); err != nil {
				t.Fatal(err)
			}
			if _, err := LoadSchemaVersions(p); err == nil {
				t.Fatalf("expected error for %s", name)
			}
		})
	}
}
