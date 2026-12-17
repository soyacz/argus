package services

import (
	"context"
	"fmt"
	"strconv"
	"strings"

	"github.com/scylladb/argus/cli/internal/api"
	"github.com/scylladb/argus/cli/internal/models"
)

// RunsOfBuild returns the runs of the Jenkins build buildID #number. A build
// that ran parallel stages has several runs.
func RunsOfBuild(ctx context.Context, client *api.Client, buildID string, number int) (models.RunsByBuild, error) {
	req, err := client.NewRequest(ctx, "GET", fmt.Sprintf(api.TestRunsByBuild, buildID, number), nil)
	if err != nil {
		return models.RunsByBuild{}, err
	}
	build, err := api.DoJSON[models.RunsByBuild](client, req)
	if err != nil {
		return models.RunsByBuild{}, fmt.Errorf("resolving build %s #%d: %w", buildID, number, err)
	}
	return build, nil
}

// IsBuildRef reports whether ref names a build as <build-id>#<build-number>.
// A run UUID has no '#'.
func IsBuildRef(ref string) bool {
	return strings.Contains(ref, "#")
}

// ParseBuildRef splits ref, written as <build-id>#<build-number>, at its last
// '#'. The build number must be a positive integer.
func ParseBuildRef(ref string) (string, int, error) {
	i := strings.LastIndex(ref, "#")
	if i < 0 {
		return "", 0, fmt.Errorf("%q is not a build: write it as <build-id>#<build-number>", ref)
	}
	buildID := strings.TrimSpace(ref[:i])
	number, err := strconv.Atoi(strings.TrimSpace(ref[i+1:]))
	if buildID == "" || err != nil || number < 1 {
		return "", 0, fmt.Errorf("%q is not a build: write it as <build-id>#<build-number>", ref)
	}
	return buildID, number, nil
}
