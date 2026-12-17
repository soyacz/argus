package cmd

import (
	"bytes"
	"context"
	"net/http"
	"net/http/httptest"
	"strconv"
	"testing"

	"github.com/rs/zerolog"
	"github.com/scylladb/argus/cli/internal/api"
	"github.com/scylladb/argus/cli/internal/output"
	"github.com/spf13/cobra"
	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"
)

func TestIssueSubmitRoute(t *testing.T) {
	tests := []struct {
		name    string
		eventID string
		want    string
	}{
		{name: "run link", eventID: "", want: "/api/v1/test/t1/run/r1/issues/submit"},
		{name: "event link", eventID: "e1", want: "/api/v1/test/t1/run/r1/issues/event/e1/submit"},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			if got := issueSubmitRoute("t1", "r1", tt.eventID); got != tt.want {
				t.Errorf("issueSubmitRoute() = %q, want %q", got, tt.want)
			}
		})
	}
}

func TestIssueRunsCmd(t *testing.T) {
	assert.Contains(t, issueCmd.Commands(), issueRunsCmd)

	assert.Error(t, issueRunsCmd.Args(issueRunsCmd, []string{}))
	assert.Error(t, issueRunsCmd.Args(issueRunsCmd, []string{"SCT-1", "SCT-2"}))
	assert.Error(t, issueRunsCmd.Args(issueRunsCmd, []string{""}))
	assert.Error(t, issueRunsCmd.Args(issueRunsCmd, []string{"  "}))
	assert.Error(t, issueRunsCmd.Args(issueRunsCmd, []string{"."}))
	assert.Error(t, issueRunsCmd.Args(issueRunsCmd, []string{" .. "}))
	assert.NoError(t, issueRunsCmd.Args(issueRunsCmd, []string{"SCT-1234"}))

	raw := issueRunsCmd.Flags().Lookup("raw")
	require.NotNil(t, raw, "issue runs is missing the --raw flag")
	assert.Equal(t, "false", raw.DefValue)
	assert.NotEmpty(t, raw.Usage)
}

const issueLinksPayload = `{
	"issue": {"key": "SCT-1234", "summary": "Nemesis fails to restart node", "subtype": "jira"},
	"links": [
		{"run_id": "run-2", "test_id": "test-1", "test_name": "longevity-100gb-4h", "plugin_name": "scylla-cluster-tests",
		 "status": "failed", "start_time": "2026-09-30T22:10:44.000Z", "build_id": "rel/g/longevity-100gb-4h",
		 "build_number": 412, "scylla_version": "2026.2.0~dev", "product_version": null,
		 "linked_on": "2026-10-01T07:02:13.540Z", "url": "https://argus/test/rel/g/longevity-100gb-4h/412"},
		{"run_id": "run-1", "test_id": "test-2", "test_name": "artifacts-ubuntu", "plugin_name": "generic",
		 "status": "passed", "start_time": "2026-09-29T08:00:00.000Z", "build_id": "rel/g/artifacts-ubuntu",
		 "build_number": 7, "scylla_version": null, "product_version": "2026.2.0", "linked_on": null,
		 "url": "https://argus/test/rel/g/artifacts-ubuntu/7", "field_added_later": 3}
	]
}`

// runIssueRuns executes `issue runs` with args against a stub API that serves
// issueLinksPayload for SCT-1234 and an empty result for any other key. It
// returns the output, JSON or --text, and the request paths the stub received.
func runIssueRuns(t *testing.T, raw, text bool, args ...string) (string, []string) {
	t.Helper()
	var paths []string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		paths = append(paths, r.URL.EscapedPath())
		payload := `{"issue": null, "links": []}`
		if r.URL.Path == "/api/v1/issues/SCT-1234/links" {
			payload = issueLinksPayload
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"status": "ok", "response": ` + payload + `}`))
	}))
	t.Cleanup(srv.Close)
	client, err := api.New(srv.URL, api.WithHTTPClient(srv.Client()))
	require.NoError(t, err)

	var buf bytes.Buffer
	ctx := contextWithLogger(context.Background(), zerolog.Nop())
	ctx = contextWithAPIClient(ctx, client)
	ctx = contextWithOutputter(ctx, output.New(&buf, text))
	issueRunsCmd.SetContext(ctx)
	require.NoError(t, issueRunsCmd.Flags().Set("raw", strconv.FormatBool(raw)))
	t.Cleanup(func() { _ = issueRunsCmd.Flags().Set("raw", "false") })

	require.NoError(t, issueRunsCmd.RunE(issueRunsCmd, args))
	return buf.String(), paths
}

func TestIssueRunsCmd_PrintsRunRows(t *testing.T) {
	out, paths := runIssueRuns(t, false, false, "SCT-1234")

	assert.Equal(t, []string{"/api/v1/issues/SCT-1234/links"}, paths)
	assert.JSONEq(t, `[
		{"id": "run-2", "test": "longevity-100gb-4h", "build_id": "rel/g/longevity-100gb-4h", "build_number": 412,
		 "version": "2026.2.0~dev", "status": "failed", "start_time": "2026-09-30T22:10:44.000Z",
		 "argus_url": "https://argus/test/rel/g/longevity-100gb-4h/412"},
		{"id": "run-1", "test": "artifacts-ubuntu", "build_id": "rel/g/artifacts-ubuntu", "build_number": 7,
		 "version": "2026.2.0", "status": "passed", "start_time": "2026-09-29T08:00:00.000Z",
		 "argus_url": "https://argus/test/rel/g/artifacts-ubuntu/7"}
	]`, out)
}

func TestIssueRunsCmd_TrimsTheKey(t *testing.T) {
	_, paths := runIssueRuns(t, false, false, " SCT-1234 ")

	assert.Equal(t, []string{"/api/v1/issues/SCT-1234/links"}, paths)
}

func TestIssueRunsCmd_UnknownKeyPrintsEmptyList(t *testing.T) {
	out, _ := runIssueRuns(t, false, false, "SCT-999999")

	assert.JSONEq(t, `[]`, out)
}

func TestIssueRunsCmd_RawPrintsThePayloadAsSent(t *testing.T) {
	out, _ := runIssueRuns(t, true, false, "SCT-1234")

	assert.JSONEq(t, issueLinksPayload, out)
}

func TestIssueRunsCmd_RawTextShowsNulls(t *testing.T) {
	out, _ := runIssueRuns(t, true, true, "SCT-999999")

	assert.Regexp(t, `│ issue\s+│ null\s+│`, out)
	assert.Regexp(t, `│ links\s+│ \[\]\s+│`, out)
}

func TestIssueRemoveCmd(t *testing.T) {
	assert.Contains(t, issueCmd.Commands(), issueRemoveCmd)
	runID := issueRemoveCmd.Flags().Lookup("run-id")
	require.NotNil(t, runID)
	assert.Equal(t, []string{"true"}, runID.Annotations[cobra.BashCompOneRequiredFlag])
	issueURL := issueRemoveCmd.Flags().Lookup("issue-url")
	require.NotNil(t, issueURL)
	assert.Empty(t, issueURL.Annotations[cobra.BashCompOneRequiredFlag])
	require.Error(t, issueRemoveCmd.Args(issueRemoveCmd, []string{"SCT-1", "SCT-2"}))
}

// runIssueRemove executes `issue remove --run-id run-1` with args. See
// runIssueRemoveFrom.
func runIssueRemove(t *testing.T, issueURL *string, args ...string) (string, []string, error) {
	t.Helper()
	return runIssueRemoveFrom(t, "run-1", issueURL, args...)
}

// runIssueRemoveFrom executes `issue remove --run-id runRef` with args against
// a stub API that links one Jira issue to run-1 and runs the build rel/job #412
// as run-1. A nil issueURL leaves --issue-url unset. It returns the output,
// the request paths and the error.
func runIssueRemoveFrom(t *testing.T, runRef string, issueURL *string, args ...string) (string, []string, error) {
	t.Helper()
	var paths []string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		paths = append(paths, r.URL.Path)
		payload := `{"deleted": "jira-1"}`
		switch r.URL.Path {
		case "/api/v1/issues/get":
			payload = `[{"issue_id": "jira-1", "run_id": "run-1", "subtype": "jira", "key": "SCT-1234",
				"permalink": "https://scylladb.atlassian.net/browse/SCT-1234"}]`
		case "/api/v1/test/rel/job/412":
			payload = `{"runs": [{"run_id": "run-1", "plugin_name": "scylla-cluster-tests"}], "url": ""}`
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"status": "ok", "response": ` + payload + `}`))
	}))
	t.Cleanup(srv.Close)
	client, err := api.New(srv.URL, api.WithHTTPClient(srv.Client()))
	require.NoError(t, err)

	var buf bytes.Buffer
	ctx := contextWithLogger(context.Background(), zerolog.Nop())
	ctx = contextWithAPIClient(ctx, client)
	ctx = contextWithOutputter(ctx, output.New(&buf, false))
	issueRemoveCmd.SetContext(ctx)
	require.NoError(t, issueRemoveCmd.Flags().Set("run-id", runRef))
	if issueURL != nil {
		require.NoError(t, issueRemoveCmd.Flags().Set("issue-url", *issueURL))
	}
	t.Cleanup(func() {
		for _, name := range []string{"run-id", "issue-url"} {
			flag := issueRemoveCmd.Flags().Lookup(name)
			_ = flag.Value.Set("")
			flag.Changed = false
		}
		issueRemoveCmd.SetContext(context.Background())
	})

	err = issueRemoveCmd.RunE(issueRemoveCmd, args)
	return buf.String(), paths, err
}

func TestIssueRemoveCmd_RemovesTheLink(t *testing.T) {
	out, paths, err := runIssueRemove(t, new("https://scylladb.atlassian.net/browse/SCT-1234"))

	require.NoError(t, err)
	assert.Equal(t, []string{"/api/v1/issues/get", "/api/v1/issues/delete"}, paths)
	assert.JSONEq(t, `[{"deleted": "jira-1"}]`, out)
}

func TestIssueRemoveCmd_NotLinked(t *testing.T) {
	out, paths, err := runIssueRemove(t, new("https://scylladb.atlassian.net/browse/SCT-9"))

	require.EqualError(t, err, "issue https://scylladb.atlassian.net/browse/SCT-9 is not linked to run run-1")
	assert.Equal(t, []string{"/api/v1/issues/get"}, paths)
	assert.Empty(t, out)
}

func TestIssueRemoveCmd_RemovesByKey(t *testing.T) {
	out, paths, err := runIssueRemove(t, nil, "sct-1234")

	require.NoError(t, err)
	assert.Equal(t, []string{"/api/v1/issues/get", "/api/v1/issues/delete"}, paths)
	assert.JSONEq(t, `[{"deleted": "jira-1"}]`, out)
}

func TestIssueRemoveCmd_NeedsKeyOrURL(t *testing.T) {
	tests := []struct {
		name     string
		issueURL *string
		args     []string
	}{
		{name: "neither"},
		{name: "both", issueURL: new("https://scylladb.atlassian.net/browse/SCT-1234"), args: []string{"SCT-1234"}},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			_, paths, err := runIssueRemove(t, tt.issueURL, tt.args...)

			require.EqualError(t, err, "give either an issue key or --issue-url")
			assert.Empty(t, paths)
		})
	}
}

func TestIssueRemoveCmd_RemovesFromBuild(t *testing.T) {
	out, paths, err := runIssueRemoveFrom(t, "rel/job#412", nil, "SCT-1234")

	require.NoError(t, err)
	assert.Equal(t, []string{"/api/v1/test/rel/job/412", "/api/v1/issues/get", "/api/v1/issues/delete"}, paths)
	assert.JSONEq(t, `[{"run_id": "run-1", "removed": [{"deleted": "jira-1"}]}]`, out)
}

func TestIssueRemoveCmd_RejectsBadBuild(t *testing.T) {
	_, paths, err := runIssueRemoveFrom(t, "rel/job#x", nil, "SCT-1234")

	require.EqualError(t, err, `"rel/job#x" is not a build: write it as <build-id>#<build-number>`)
	assert.Empty(t, paths)
}
