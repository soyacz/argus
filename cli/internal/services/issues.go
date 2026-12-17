package services

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/url"
	"slices"
	"strings"

	"github.com/scylladb/argus/cli/internal/api"
	"github.com/scylladb/argus/cli/internal/models"
)

// IssueService backs the `issue runs` and `issue remove` commands: it looks up
// the runs linked to an issue key and removes the link between an issue and a
// run. Responses are not cached, so a link added a moment ago shows.
type IssueService struct {
	client *api.Client
}

// NewIssueService constructs an [IssueService].
func NewIssueService(client *api.Client) *IssueService {
	return &IssueService{client: client}
}

// Links returns the runs linked to the issue held under key, newest first, and
// the payload as the API sent it in [models.IssueLinks.Raw]. The server
// uppercases the key and rejects one that fits no tracker's key format. A
// well-formed key Argus does not hold gives no links, and Raw holds
// {"issue": null, "links": []}.
func (s *IssueService) Links(ctx context.Context, key string) (models.IssueLinks, error) {
	req, err := s.client.NewRequest(ctx, "GET", fmt.Sprintf(api.IssueLinks, url.PathEscape(key)), nil)
	if err != nil {
		return models.IssueLinks{}, err
	}
	return api.DoJSON[models.IssueLinks](s.client, req)
}

// linkedIssue holds the fields of one row of GET /api/v1/issues/get that
// [IssueMatch] reads.
type linkedIssue struct {
	IssueID   string      `json:"issue_id"`
	Subtype   string      `json:"subtype"`
	URL       string      `json:"url"`
	Permalink string      `json:"permalink"`
	Key       string      `json:"key"`
	Owner     string      `json:"owner"`
	Repo      string      `json:"repo"`
	Number    json.Number `json:"number"`
}

// address is the URL of the issue: the permalink of a Jira issue, the URL of
// a GitHub issue.
func (i linkedIssue) address() string {
	if i.Subtype == "jira" {
		return i.Permalink
	}
	return i.URL
}

// keys are the short names of the issue: the key of a Jira issue, and
// owner/repo#number and repo#number for a GitHub issue.
func (i linkedIssue) keys() []string {
	switch i.Subtype {
	case "jira":
		return []string{i.Key}
	case "github":
		n := i.Number.String()
		return []string{i.Owner + "/" + i.Repo + "#" + n, i.Repo + "#" + n}
	}
	return nil
}

// name is the full short name of the issue: the key of a Jira issue,
// owner/repo#number for a GitHub issue, else its URL.
func (i linkedIssue) name() string {
	if keys := i.keys(); len(keys) > 0 {
		return keys[0]
	}
	return i.address()
}

// IssueMatch selects the rows of one issue among the issues of a run.
type IssueMatch struct {
	// Issue is the key or the URL as the user gave it.
	Issue string
	match func(linkedIssue) bool
}

// MatchURL matches the issue at issueURL: the permalink of a Jira issue or the
// URL of a GitHub issue. A trailing slash on either URL does not change the
// match.
func MatchURL(issueURL string) (IssueMatch, error) {
	want := normalizeIssueURL(issueURL)
	if want == "" {
		return IssueMatch{}, errors.New("the issue URL is empty")
	}
	return IssueMatch{Issue: issueURL, match: func(issue linkedIssue) bool {
		return normalizeIssueURL(issue.address()) == want
	}}, nil
}

// MatchKey matches the issue with the short name key: a Jira key, such as
// SCT-1234, or a GitHub issue as owner/repo#number or repo#number. The match
// ignores case.
func MatchKey(key string) (IssueMatch, error) {
	want := strings.TrimSpace(key)
	if want == "" {
		return IssueMatch{}, errors.New("the issue key is empty")
	}
	return IssueMatch{Issue: want, match: func(issue linkedIssue) bool {
		return slices.ContainsFunc(issue.keys(), func(k string) bool { return strings.EqualFold(k, want) })
	}}, nil
}

// Remove removes the issue from the run runID and from every SCT event of that
// run it is attached to. It sends one delete request for each matching issue
// ID and returns the delete responses in the order of the run's issues. It
// fails before any delete when no row matches, or when the rows name more than
// one issue, such as repo#number for two owners. When a delete fails, it
// returns the responses of the deletes before it with the error.
func (s *IssueService) Remove(ctx context.Context, runID string, m IssueMatch) ([]json.RawMessage, error) {
	rows, err := s.linked(ctx, runID, m)
	if err != nil {
		return nil, err
	}
	if len(rows) == 0 {
		return nil, fmt.Errorf("issue %s is not linked to run %s", m.Issue, runID)
	}
	if err := checkOneIssue(m, rows, "run "+runID); err != nil {
		return nil, err
	}
	return s.deleteLinks(ctx, runID, rows)
}

// RunRemoval holds the delete responses of one run of a build.
type RunRemoval struct {
	RunID   string            `json:"run_id"`
	Removed []json.RawMessage `json:"removed"`
}

// RemoveFromBuild removes the issue from every run of the build buildID
// #number that links it, as [IssueService.Remove] does for one run. It reads
// the issues of all runs before any delete, so the checks of Remove cover the
// whole build. It returns one [RunRemoval] for each run that lost the link, in
// the order of the build lookup. When a delete fails, it returns the removals
// before it with the error.
func (s *IssueService) RemoveFromBuild(
	ctx context.Context, buildID string, number int, m IssueMatch,
) ([]RunRemoval, error) {
	build, err := RunsOfBuild(ctx, s.client, buildID, number)
	if err != nil {
		return nil, err
	}
	scope := fmt.Sprintf("build %s #%d", buildID, number)
	rowsByRun := make([][]linkedIssue, len(build.Runs))
	var all []linkedIssue
	for i, run := range build.Runs {
		if rowsByRun[i], err = s.linked(ctx, run.RunID, m); err != nil {
			return nil, err
		}
		all = append(all, rowsByRun[i]...)
	}
	if len(all) == 0 {
		return nil, fmt.Errorf("issue %s is not linked to any run of %s", m.Issue, scope)
	}
	if err := checkOneIssue(m, all, scope); err != nil {
		return nil, err
	}

	var removals []RunRemoval
	for i, run := range build.Runs {
		if len(rowsByRun[i]) == 0 {
			continue
		}
		results, err := s.deleteLinks(ctx, run.RunID, rowsByRun[i])
		if len(results) > 0 {
			removals = append(removals, RunRemoval{RunID: run.RunID, Removed: results})
		}
		if err != nil {
			return removals, err
		}
	}
	return removals, nil
}

// linked returns the rows of the issues of the run runID that m matches.
func (s *IssueService) linked(ctx context.Context, runID string, m IssueMatch) ([]linkedIssue, error) {
	route := fmt.Sprintf("%s?filterKey=run_id&id=%s", api.IssuesGet, url.QueryEscape(runID))
	req, err := s.client.NewRequest(ctx, "GET", route, nil)
	if err != nil {
		return nil, err
	}
	issues, err := api.DoJSON[[]linkedIssue](s.client, req)
	if err != nil {
		return nil, err
	}
	return slices.DeleteFunc(issues, func(row linkedIssue) bool { return !m.match(row) }), nil
}

// checkOneIssue fails when rows name more than one issue in scope.
func checkOneIssue(m IssueMatch, rows []linkedIssue, scope string) error {
	var names []string
	for _, row := range rows {
		if name := row.name(); !slices.ContainsFunc(names, func(n string) bool { return strings.EqualFold(n, name) }) {
			names = append(names, name)
		}
	}
	if len(names) > 1 {
		return fmt.Errorf("issue %s matches several issues of %s, give one of: %s",
			m.Issue, scope, strings.Join(names, ", "))
	}
	return nil
}

// deleteLinks sends one delete request for each issue ID of rows. When a
// delete fails, it returns the responses of the deletes before it with the
// error.
func (s *IssueService) deleteLinks(ctx context.Context, runID string, rows []linkedIssue) ([]json.RawMessage, error) {
	var results []json.RawMessage
	deleted := map[string]bool{}
	for _, row := range rows {
		if deleted[row.IssueID] {
			continue
		}
		deleted[row.IssueID] = true
		body := map[string]string{"issue_id": row.IssueID, "run_id": runID}
		req, err := s.client.NewRequest(ctx, "POST", api.IssueDelete, body)
		if err != nil {
			return results, err
		}
		result, err := api.DoJSON[json.RawMessage](s.client, req)
		if err != nil {
			return results, err
		}
		results = append(results, result)
	}
	return results, nil
}

func normalizeIssueURL(u string) string {
	return strings.TrimRight(strings.TrimSpace(u), "/")
}
