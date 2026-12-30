// Built inside the pinned Argo CD source tree by application-inventory.py.
package main

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"

	log "github.com/sirupsen/logrus"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/yaml"

	"github.com/argoproj/argo-cd/v3/applicationset/controllers/template"
	"github.com/argoproj/argo-cd/v3/applicationset/generators"
	"github.com/argoproj/argo-cd/v3/applicationset/services"
	"github.com/argoproj/argo-cd/v3/applicationset/utils"
	"github.com/argoproj/argo-cd/v3/pkg/apis/application/v1alpha1"
	"github.com/argoproj/argo-cd/v3/util/git"
	"k8s.io/apimachinery/pkg/runtime"
)

// Replace the repo-server RPC with reads from an already checked-out Git tree.
// LsFiles is the same method the real repo-server calls.
type checkout struct {
	services.Repos
	root, url, revision string
	newGlobbing         bool
}

func (c checkout) GetFiles(ctx context.Context, repoURL, revision, _ string, pattern string, _ bool, _ *v1alpha1.SourceIntegrity) (map[string][]byte, error) {
	if repoURL != c.url || revision != c.revision {
		return nil, fmt.Errorf("no fixture for %s at %s", repoURL, revision)
	}
	client, err := git.NewClientExt(repoURL, c.root, git.NopCreds{}, false, false, "", "")
	if err != nil {
		return nil, err
	}
	paths, err := client.LsFiles(ctx, pattern, c.newGlobbing)
	if err != nil {
		return nil, err
	}
	files := make(map[string][]byte, len(paths))
	for _, path := range paths {
		files[path], err = os.ReadFile(filepath.Join(c.root, path))
		if err != nil {
			return nil, err
		}
	}
	return files, nil
}

func generate(args []string) error {
	if len(args) < 5 {
		return fmt.Errorf("usage: generate APPSET CHECKOUT REPO_URL REVISION NEW_GLOBBING [DECLARATION...]")
	}
	raw, err := os.ReadFile(args[0])
	if err != nil {
		return err
	}
	var set v1alpha1.ApplicationSet
	if err := yaml.UnmarshalStrict(raw, &set); err != nil {
		return err
	}
	repo := checkout{root: args[1], url: args[2], revision: args[3], newGlobbing: args[4] == "true"}
	for _, generator := range set.Spec.Generators {
		if generator.Git == nil || len(generator.Git.Directories) != 0 || len(generator.Git.Files) == 0 {
			return fmt.Errorf("%s: expected a Git file generator", set.Name)
		}
		for _, file := range generator.Git.Files {
			if file.Exclude {
				continue
			}
			files, err := repo.GetFiles(context.Background(), generator.Git.RepoURL, generator.Git.Revision, "", file.Path, false, nil)
			if err != nil {
				return err
			}
			if len(files) == 0 {
				return fmt.Errorf("%s: glob %q matched no files", set.Name, file.Path)
			}
		}
	}
	scheme := runtime.NewScheme()
	if err := v1alpha1.AddToScheme(scheme); err != nil {
		return err
	}
	client := fake.NewClientBuilder().WithScheme(scheme).Build()
	registered := map[string]generators.Generator{"Git": generators.NewGitGenerator(repo, set.Namespace)}
	apps, _, err := template.GenerateApplications(log.NewEntry(log.StandardLogger()), set, registered, &utils.Render{}, client)
	if err != nil {
		return err
	}
	// Serialize both sides through the same API types so omitted zero values
	// (for example the empty core API group) compare like Kubernetes objects.
	var declarations []v1alpha1.Application
	for _, path := range args[5:] {
		body, err := os.ReadFile(path)
		if err != nil {
			return err
		}
		var app v1alpha1.Application
		if err := yaml.UnmarshalStrict(body, &app); err != nil {
			return fmt.Errorf("%s: %w", path, err)
		}
		declarations = append(declarations, app)
	}
	return json.NewEncoder(os.Stdout).Encode(map[string][]v1alpha1.Application{
		"generated": apps, "declared": declarations,
	})
}

func main() {
	if err := generate(os.Args[1:]); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
