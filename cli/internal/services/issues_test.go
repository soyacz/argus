package services_test

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"slices"
	"testing"

	"github.com/scylladb/argus/cli/internal/api"
	"github.com/scylladb/argus/cli/internal/services"
	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"
)

// newIssueSvc spins up an httptest server for mux and returns an IssueService
// wired to it.
func newIssueSvc(t *testing.T, mux *http.ServeMux) *services.IssueService {
	t.Helper()
	srv := httptest.NewServer(mux)
	t.Cleanup(srv.Close)
	client, err := api.New(srv.URL, api.WithHTTPClient(srv.Client()))
	require.NoError(t, err)
	return services.NewIssueService(client)
}

func TestIssueService_Links(t *testing.T) {
	t.Parallel()
	mux := http.NewServeMux()
	mux.HandleFunc("/api/v1/issues/SCT-1234/links", func(w http.ResponseWriter, _ *http.Request) {
		jsonOK(t, w, json.RawMessage(`{
			"issue": {"key": "SCT-1234", "summary": "Nemesis fails to restart node", "state": "in progress",
				"permalink": "https://scylladb.atlassian.net/browse/SCT-1234", "subtype": "jira"},
			"links": [
				{"run_id": "run-2", "test_id": "test-1", "test_name": "longevity-100gb-4h", "plugin_name": "scylla-cluster-tests",
				 "status": "failed", "start_time": "2026-09-30T22:10:44.000Z", "build_id": "rel/g/longevity-100gb-4h",
				 "build_number": 412, "scylla_version": "2026.2.0~dev", "product_version": null,
				 "linked_on": "2026-10-01T07:02:13.540Z", "url": "https://argus/test/rel/g/longevity-100gb-4h/412"},
				{"run_id": "run-1", "test_id": "test-2", "test_name": "artifacts-ubuntu", "plugin_name": "generic",
				 "status": "passed", "start_time": "2026-09-29T08:00:00.000Z", "build_id": "rel/g/artifacts-ubuntu",
				 "build_number": 7, "scylla_version": null, "product_version": "2026.2.0", "linked_on": null,
				 "url": "https://argus/test/rel/g/artifacts-ubuntu/7"}
			]
		}`))
	})

	links, err := newIssueSvc(t, mux).Links(context.Background(), "SCT-1234")

	require.NoError(t, err)
	assert.Contains(t, string(links.Raw()), `"key":"SCT-1234"`)
	assert.Contains(t, string(links.Raw()), `"plugin_name":"generic"`)
	require.Len(t, links.Links, 2)
	assert.Equal(t, "run-2", links.Links[0].RunID)
	assert.Equal(t, "longevity-100gb-4h", links.Links[0].TestName)
	require.NotNil(t, links.Links[0].BuildNumber)
	assert.Equal(t, 412, *links.Links[0].BuildNumber)
	assert.Equal(t, "https://argus/test/rel/g/longevity-100gb-4h/412", links.Links[0].URL)
	assert.Equal(t, "run-1", links.Links[1].RunID)
	assert.Equal(t, "2026.2.0", links.Summaries()[1].Version)
}

func TestIssueService_Links_UnknownKey(t *testing.T) {
	t.Parallel()
	mux := http.NewServeMux()
	mux.HandleFunc("/api/v1/issues/SCT-999999/links", func(w http.ResponseWriter, _ *http.Request) {
		jsonOK(t, w, json.RawMessage(`{"issue": null, "links": []}`))
	})

	links, err := newIssueSvc(t, mux).Links(context.Background(), "SCT-999999")

	require.NoError(t, err)
	assert.JSONEq(t, `{"issue": null, "links": []}`, string(links.Raw()))
	raw, err := json.Marshal(links.Summaries())
	require.NoError(t, err)
	assert.JSONEq(t, `[]`, string(raw))
}

func TestIssueService_Links_RejectedKey(t *testing.T) {
	t.Parallel()
	mux := http.NewServeMux()
	mux.HandleFunc("/api/v1/issues/SCT1234/links", func(w http.ResponseWriter, _ *http.Request) {
		jsonErr(t, w, "Not an issue key: 'SCT1234'. Expected a Jira key such as SCT-1234.")
	})

	_, err := newIssueSvc(t, mux).Links(context.Background(), "SCT1234")

	require.Error(t, err)
	assert.Contains(t, err.Error(), "Not an issue key: 'SCT1234'")
}

func matchURL(t *testing.T, issueURL string) services.IssueMatch {
	t.Helper()
	m, err := services.MatchURL(issueURL)
	require.NoError(t, err)
	return m
}

func matchKey(t *testing.T, key string) services.IssueMatch {
	t.Helper()
	m, err := services.MatchKey(key)
	require.NoError(t, err)
	return m
}

// runIssuesPayload is the /issues/get response for run-1: one GitHub issue and
// one Jira issue.
const runIssuesPayload = `[
	{"id": "gh-1", "issue_id": "gh-1", "run_id": "run-1", "subtype": "github",
	 "owner": "scylladb", "repo": "scylladb", "number": 42, "url": "https://github.com/scylladb/scylladb/issues/42"},
	{"id": "jira-1", "issue_id": "jira-1", "run_id": "run-1", "subtype": "jira",
	 "key": "SCT-1234", "permalink": "https://scylladb.atlassian.net/browse/SCT-1234",
	 "url": "https://example.com/jira-url-field"}
]`

// newRemoveMux serves runIssuesPayload for run-1 and records the body of each
// delete request in deletes.
func newRemoveMux(t *testing.T, deletes *[]map[string]string) *http.ServeMux {
	t.Helper()
	mux := http.NewServeMux()
	mux.HandleFunc("/api/v1/issues/get", func(w http.ResponseWriter, r *http.Request) {
		assert.Equal(t, "run_id", r.URL.Query().Get("filterKey"))
		assert.Equal(t, "run-1", r.URL.Query().Get("id"))
		jsonOK(t, w, json.RawMessage(runIssuesPayload))
	})
	mux.HandleFunc("/api/v1/issues/delete", func(w http.ResponseWriter, r *http.Request) {
		assert.Equal(t, http.MethodPost, r.Method)
		var body map[string]string
		assert.NoError(t, json.NewDecoder(r.Body).Decode(&body))
		*deletes = append(*deletes, body)
		jsonOK(t, w, map[string]string{"deleted": body["issue_id"]})
	})
	return mux
}

func TestIssueService_Remove(t *testing.T) {
	t.Parallel()
	tests := []struct {
		name     string
		issueURL string
		issueID  string
	}{
		{name: "jira permalink", issueURL: "https://scylladb.atlassian.net/browse/SCT-1234", issueID: "jira-1"},
		{name: "github url", issueURL: "https://github.com/scylladb/scylladb/issues/42", issueID: "gh-1"},
		{name: "trailing slash", issueURL: "https://github.com/scylladb/scylladb/issues/42/", issueID: "gh-1"},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			t.Parallel()
			var deletes []map[string]string
			svc := newIssueSvc(t, newRemoveMux(t, &deletes))

			results, err := svc.Remove(context.Background(), "run-1", matchURL(t, tt.issueURL))

			require.NoError(t, err)
			assert.Equal(t, []map[string]string{{"issue_id": tt.issueID, "run_id": "run-1"}}, deletes)
			require.Len(t, results, 1)
			assert.JSONEq(t, `{"deleted": "`+tt.issueID+`"}`, string(results[0]))
		})
	}
}

func TestIssueService_Remove_NotLinked(t *testing.T) {
	t.Parallel()
	var deletes []map[string]string
	svc := newIssueSvc(t, newRemoveMux(t, &deletes))

	_, err := svc.Remove(context.Background(), "run-1", matchURL(t, "https://scylladb.atlassian.net/browse/SCT-9"))

	require.EqualError(t, err, "issue https://scylladb.atlassian.net/browse/SCT-9 is not linked to run run-1")
	assert.Empty(t, deletes)
}

func TestMatchURL_Empty(t *testing.T) {
	t.Parallel()
	for _, issueURL := range []string{"", " ", "/"} {
		_, err := services.MatchURL(issueURL)

		require.EqualError(t, err, "the issue URL is empty")
	}
}

func TestIssueService_Remove_MatchesTheFieldOfTheSubtype(t *testing.T) {
	t.Parallel()
	var deletes []map[string]string
	svc := newIssueSvc(t, newRemoveMux(t, &deletes))

	_, err := svc.Remove(context.Background(), "run-1", matchURL(t, "https://example.com/jira-url-field"))

	require.Error(t, err)
	assert.Empty(t, deletes)
}

func TestIssueService_Remove_DeleteFails(t *testing.T) {
	t.Parallel()
	mux := http.NewServeMux()
	mux.HandleFunc("/api/v1/issues/get", func(w http.ResponseWriter, _ *http.Request) {
		jsonOK(t, w, json.RawMessage(runIssuesPayload))
	})
	mux.HandleFunc("/api/v1/issues/delete", func(w http.ResponseWriter, _ *http.Request) {
		jsonErr(t, w, "delete failed")
	})

	_, err := newIssueSvc(t, mux).Remove(context.Background(), "run-1", matchURL(t, "https://github.com/scylladb/scylladb/issues/42"))

	require.Error(t, err)
	assert.Contains(t, err.Error(), "delete failed")
}

func TestIssueService_Remove_PartialFailureKeepsResults(t *testing.T) {
	t.Parallel()
	mux := http.NewServeMux()
	mux.HandleFunc("/api/v1/issues/get", func(w http.ResponseWriter, _ *http.Request) {
		jsonOK(t, w, json.RawMessage(`[
			{"issue_id": "gh-1", "subtype": "github", "url": "https://github.com/scylladb/scylladb/issues/42"},
			{"issue_id": "gh-2", "subtype": "github", "url": "https://github.com/scylladb/scylladb/issues/42/"}
		]`))
	})
	mux.HandleFunc("/api/v1/issues/delete", func(w http.ResponseWriter, r *http.Request) {
		var body map[string]string
		assert.NoError(t, json.NewDecoder(r.Body).Decode(&body))
		if body["issue_id"] == "gh-2" {
			jsonErr(t, w, "delete failed")
			return
		}
		jsonOK(t, w, map[string]string{"deleted": body["issue_id"]})
	})

	results, err := newIssueSvc(t, mux).Remove(context.Background(), "run-1", matchURL(t, "https://github.com/scylladb/scylladb/issues/42"))

	require.Error(t, err)
	require.Len(t, results, 1)
	assert.JSONEq(t, `{"deleted": "gh-1"}`, string(results[0]))
}

func TestIssueService_Remove_EventLinks(t *testing.T) {
	t.Parallel()
	mux := http.NewServeMux()
	mux.HandleFunc("/api/v1/issues/get", func(w http.ResponseWriter, _ *http.Request) {
		jsonOK(t, w, json.RawMessage(`[
			{"issue_id": "jira-1", "run_id": "run-1", "event_id": "event-1", "subtype": "jira",
			 "permalink": "https://scylladb.atlassian.net/browse/SCT-1234"},
			{"issue_id": "jira-1", "run_id": "run-1", "event_id": "event-2", "subtype": "jira",
			 "permalink": "https://scylladb.atlassian.net/browse/SCT-1234"},
			{"issue_id": "jira-2", "run_id": "run-1", "event_id": null, "subtype": "jira",
			 "permalink": "https://scylladb.atlassian.net/browse/SCT-1234"},
			{"issue_id": "gh-1", "run_id": "run-1", "event_id": "event-1", "subtype": "github",
			 "url": "https://github.com/scylladb/scylladb/issues/42"}
		]`))
	})
	var deletes []map[string]string
	mux.HandleFunc("/api/v1/issues/delete", func(w http.ResponseWriter, r *http.Request) {
		var body map[string]string
		assert.NoError(t, json.NewDecoder(r.Body).Decode(&body))
		deletes = append(deletes, body)
		jsonOK(t, w, map[string]string{"deleted": body["issue_id"]})
	})

	results, err := newIssueSvc(t, mux).Remove(context.Background(), "run-1", matchURL(t, "https://scylladb.atlassian.net/browse/SCT-1234"))

	require.NoError(t, err)
	assert.Equal(t, []map[string]string{
		{"issue_id": "jira-1", "run_id": "run-1"},
		{"issue_id": "jira-2", "run_id": "run-1"},
	}, deletes)
	assert.Len(t, results, 2)
}

func TestIssueService_Remove_ByKey(t *testing.T) {
	t.Parallel()
	tests := []struct {
		key     string
		issueID string
	}{
		{key: "SCT-1234", issueID: "jira-1"},
		{key: " sct-1234 ", issueID: "jira-1"},
		{key: "scylladb/scylladb#42", issueID: "gh-1"},
		{key: "ScyllaDB/ScyllaDB#42", issueID: "gh-1"},
		{key: "scylladb#42", issueID: "gh-1"},
	}
	for _, tt := range tests {
		t.Run(tt.key, func(t *testing.T) {
			t.Parallel()
			var deletes []map[string]string
			svc := newIssueSvc(t, newRemoveMux(t, &deletes))

			results, err := svc.Remove(context.Background(), "run-1", matchKey(t, tt.key))

			require.NoError(t, err)
			assert.Equal(t, []map[string]string{{"issue_id": tt.issueID, "run_id": "run-1"}}, deletes)
			require.Len(t, results, 1)
			assert.JSONEq(t, `{"deleted": "`+tt.issueID+`"}`, string(results[0]))
		})
	}
}

func TestIssueService_Remove_ByKeyNotLinked(t *testing.T) {
	t.Parallel()
	for _, key := range []string{"SCT-9", "scylladb#4", "other/scylladb#42", "https://scylladb.atlassian.net/browse/SCT-1234"} {
		var deletes []map[string]string
		svc := newIssueSvc(t, newRemoveMux(t, &deletes))

		_, err := svc.Remove(context.Background(), "run-1", matchKey(t, key))

		require.EqualError(t, err, "issue "+key+" is not linked to run run-1")
		assert.Empty(t, deletes)
	}
}

func TestIssueService_Remove_ByKeySeveralOwners(t *testing.T) {
	t.Parallel()
	mux := http.NewServeMux()
	mux.HandleFunc("/api/v1/issues/get", func(w http.ResponseWriter, _ *http.Request) {
		jsonOK(t, w, json.RawMessage(`[
			{"issue_id": "gh-1", "subtype": "github", "owner": "scylladb", "repo": "scylladb", "number": 42},
			{"issue_id": "gh-2", "subtype": "github", "owner": "fork", "repo": "scylladb", "number": 42}
		]`))
	})
	var deletes []map[string]string
	mux.HandleFunc("/api/v1/issues/delete", func(w http.ResponseWriter, r *http.Request) {
		var body map[string]string
		assert.NoError(t, json.NewDecoder(r.Body).Decode(&body))
		deletes = append(deletes, body)
		jsonOK(t, w, map[string]string{"deleted": body["issue_id"]})
	})
	svc := newIssueSvc(t, mux)

	_, err := svc.Remove(context.Background(), "run-1", matchKey(t, "scylladb#42"))

	require.EqualError(t, err,
		"issue scylladb#42 matches several issues of run run-1, give one of: scylladb/scylladb#42, fork/scylladb#42")
	assert.Empty(t, deletes)

	results, err := svc.Remove(context.Background(), "run-1", matchKey(t, "fork/scylladb#42"))

	require.NoError(t, err)
	assert.Len(t, results, 1)
	assert.Equal(t, []map[string]string{{"issue_id": "gh-2", "run_id": "run-1"}}, deletes)
}

func TestMatchKey_Empty(t *testing.T) {
	t.Parallel()
	for _, key := range []string{"", " "} {
		_, err := services.MatchKey(key)

		require.EqualError(t, err, "the issue key is empty")
	}
}

func TestParseBuildRef(t *testing.T) {
	t.Parallel()
	buildID, number, err := services.ParseBuildRef("scylla-master/longevity/longevity-10gb-3h-test#412")
	require.NoError(t, err)
	assert.Equal(t, "scylla-master/longevity/longevity-10gb-3h-test", buildID)
	assert.Equal(t, 412, number)

	for _, ref := range []string{"#412", "job#", "job#abc", "job#0", "job#-1", "job"} {
		_, _, err := services.ParseBuildRef(ref)
		require.EqualError(t, err, `"`+ref+`" is not a build: write it as <build-id>#<build-number>`, ref)
	}
}

func TestIsBuildRef(t *testing.T) {
	t.Parallel()
	assert.True(t, services.IsBuildRef("job#412"))
	assert.False(t, services.IsBuildRef("8a1c0d2e-3f4b-4a5c-8d6e-7f8091a2b3c4"))
}

// newBuildRemoveMux serves the build job #412 with the runs runIDs. Each run
// in linked links the Jira issue SCT-1234 as jira-<run>. It records the body
// of each delete request in deletes.
func newBuildRemoveMux(t *testing.T, runIDs, linked []string, deletes *[]map[string]string) *http.ServeMux {
	t.Helper()
	mux := http.NewServeMux()
	mux.HandleFunc("/api/v1/test/rel/job/412", func(w http.ResponseWriter, _ *http.Request) {
		runs := make([]map[string]string, 0, len(runIDs))
		for _, id := range runIDs {
			runs = append(runs, map[string]string{"run_id": id, "plugin_name": "scylla-cluster-tests"})
		}
		jsonOK(t, w, map[string]any{"runs": runs, "url": "https://argus/test/rel/job/412"})
	})
	mux.HandleFunc("/api/v1/test/rel/job/413", func(w http.ResponseWriter, _ *http.Request) {
		jsonErr(t, w, "Run not found for rel/job #413")
	})
	mux.HandleFunc("/api/v1/issues/get", func(w http.ResponseWriter, r *http.Request) {
		runID := r.URL.Query().Get("id")
		rows := []map[string]string{}
		if slices.Contains(linked, runID) {
			rows = append(rows, map[string]string{
				"issue_id": "jira-" + runID, "run_id": runID, "subtype": "jira", "key": "SCT-1234",
				"permalink": "https://scylladb.atlassian.net/browse/SCT-1234",
			})
		}
		jsonOK(t, w, rows)
	})
	mux.HandleFunc("/api/v1/issues/delete", func(w http.ResponseWriter, r *http.Request) {
		var body map[string]string
		assert.NoError(t, json.NewDecoder(r.Body).Decode(&body))
		*deletes = append(*deletes, body)
		jsonOK(t, w, map[string]string{"deleted": body["issue_id"]})
	})
	return mux
}

func TestIssueService_RemoveFromBuild(t *testing.T) {
	t.Parallel()
	tests := []struct {
		name   string
		runIDs []string
		linked []string
	}{
		{name: "one run", runIDs: []string{"run-1"}, linked: []string{"run-1"}},
		{name: "some runs link the issue", runIDs: []string{"run-1", "run-2", "run-3"}, linked: []string{"run-1", "run-3"}},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			t.Parallel()
			var deletes []map[string]string
			svc := newIssueSvc(t, newBuildRemoveMux(t, tt.runIDs, tt.linked, &deletes))

			removals, err := svc.RemoveFromBuild(context.Background(), "rel/job", 412, matchKey(t, "SCT-1234"))

			require.NoError(t, err)
			var wantDeletes []map[string]string
			var wantRuns []string
			for _, id := range tt.linked {
				wantDeletes = append(wantDeletes, map[string]string{"issue_id": "jira-" + id, "run_id": id})
				wantRuns = append(wantRuns, id)
			}
			assert.Equal(t, wantDeletes, deletes)
			var runs []string
			for _, r := range removals {
				runs = append(runs, r.RunID)
				require.Len(t, r.Removed, 1)
				assert.JSONEq(t, `{"deleted": "jira-`+r.RunID+`"}`, string(r.Removed[0]))
			}
			assert.Equal(t, wantRuns, runs)
		})
	}
}

func TestIssueService_RemoveFromBuild_NotLinked(t *testing.T) {
	t.Parallel()
	var deletes []map[string]string
	svc := newIssueSvc(t, newBuildRemoveMux(t, []string{"run-1", "run-2"}, nil, &deletes))

	removals, err := svc.RemoveFromBuild(context.Background(), "rel/job", 412, matchKey(t, "SCT-1234"))

	require.EqualError(t, err, "issue SCT-1234 is not linked to any run of build rel/job #412")
	assert.Nil(t, removals)
	assert.Empty(t, deletes)
}

func TestIssueService_RemoveFromBuild_UnknownBuild(t *testing.T) {
	t.Parallel()
	var deletes []map[string]string
	svc := newIssueSvc(t, newBuildRemoveMux(t, nil, nil, &deletes))

	_, err := svc.RemoveFromBuild(context.Background(), "rel/job", 413, matchKey(t, "SCT-1234"))

	require.Error(t, err)
	assert.Contains(t, err.Error(), "resolving build rel/job #413")
	assert.Contains(t, err.Error(), "Run not found for rel/job #413")
	assert.Empty(t, deletes)
}

func TestIssueService_RemoveFromBuild_SeveralOwnersAcrossRuns(t *testing.T) {
	t.Parallel()
	mux := http.NewServeMux()
	mux.HandleFunc("/api/v1/test/rel/job/412", func(w http.ResponseWriter, _ *http.Request) {
		jsonOK(t, w, json.RawMessage(`{"runs": [
			{"run_id": "run-1", "plugin_name": "scylla-cluster-tests"},
			{"run_id": "run-2", "plugin_name": "scylla-cluster-tests"}
		], "url": ""}`))
	})
	mux.HandleFunc("/api/v1/issues/get", func(w http.ResponseWriter, r *http.Request) {
		owner := map[string]string{"run-1": "scylladb", "run-2": "fork"}[r.URL.Query().Get("id")]
		jsonOK(t, w, []map[string]any{
			{"issue_id": "gh-" + owner, "subtype": "github", "owner": owner, "repo": "scylladb", "number": 42},
		})
	})
	var deletes int
	mux.HandleFunc("/api/v1/issues/delete", func(w http.ResponseWriter, _ *http.Request) {
		deletes++
		jsonOK(t, w, map[string]string{})
	})
	svc := newIssueSvc(t, mux)

	removals, err := svc.RemoveFromBuild(context.Background(), "rel/job", 412, matchKey(t, "scylladb#42"))

	require.EqualError(t, err,
		"issue scylladb#42 matches several issues of build rel/job #412, give one of: scylladb/scylladb#42, fork/scylladb#42")
	assert.Nil(t, removals)
	assert.Zero(t, deletes)
}
