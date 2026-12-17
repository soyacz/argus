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
// [IssueService.Remove] reads.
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

// Remove removes the issue at issueURL from the run runID and from every SCT
// event of that run it is attached to. A trailing slash on either URL does not
// change the match. See [IssueService.remove] for the results and the errors.
func (s *IssueService) Remove(ctx context.Context, runID, issueURL string) ([]json.RawMessage, error) {
	want := normalizeIssueURL(issueURL)
	if want == "" {
		return nil, errors.New("the issue URL is empty")
	}
	return s.remove(ctx, runID, issueURL, func(issue linkedIssue) bool {
		return normalizeIssueURL(issue.address()) == want
	})
}

// RemoveKey removes the issue with the short name key from the run runID and
// from every SCT event of that run it is attached to. The key is a Jira key,
// such as SCT-1234, or a GitHub issue as owner/repo#number or repo#number. The
// match ignores case. See [IssueService.remove] for the results and the errors.
func (s *IssueService) RemoveKey(ctx context.Context, runID, key string) ([]json.RawMessage, error) {
	want := strings.TrimSpace(key)
	if want == "" {
		return nil, errors.New("the issue key is empty")
	}
	return s.remove(ctx, runID, want, func(issue linkedIssue) bool {
		return slices.ContainsFunc(issue.keys(), func(k string) bool { return strings.EqualFold(k, want) })
	})
}

// remove finds the rows of the run's issues that match, then sends one delete
// request for each matching issue ID. It returns the delete responses in the
// order of the run's issues, or an error when no row matches. When a delete
// fails, it returns the responses of the deletes before it with the error.
func (s *IssueService) remove(
	ctx context.Context, runID, issue string, match func(linkedIssue) bool,
) ([]json.RawMessage, error) {
	route := fmt.Sprintf("%s?filterKey=run_id&id=%s", api.IssuesGet, url.QueryEscape(runID))
	req, err := s.client.NewRequest(ctx, "GET", route, nil)
	if err != nil {
		return nil, err
	}
	issues, err := api.DoJSON[[]linkedIssue](s.client, req)
	if err != nil {
		return nil, err
	}

	var results []json.RawMessage
	deleted := map[string]bool{}
	for _, row := range issues {
		if !match(row) || deleted[row.IssueID] {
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
	if results == nil {
		return nil, fmt.Errorf("issue %s is not linked to run %s", issue, runID)
	}
	return results, nil
}

func normalizeIssueURL(u string) string {
	return strings.TrimRight(strings.TrimSpace(u), "/")
}
