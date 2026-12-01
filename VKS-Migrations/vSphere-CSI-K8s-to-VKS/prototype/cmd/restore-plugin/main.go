package main

import (
	"context"
	"time"

	"github.com/sirupsen/logrus"
	"github.com/vmware-tanzu/velero/pkg/plugin/framework"
	"github.com/vmware-tanzu/velero/pkg/plugin/velero"
	client "k8s.io/client-go/kubernetes/typed/core/v1"
	"k8s.io/client-go/rest"
	"vks-migrations/fcd-handoff/internal/handoff"
)

type action struct{ kube client.CoreV1Interface }

func (*action) AppliesTo() (velero.ResourceSelector, error) {
	return velero.ResourceSelector{IncludedResources: []string{"deployments.apps"}}, nil
}

func (a *action) Execute(input *velero.RestoreItemActionExecuteInput) (*velero.RestoreItemActionExecuteOutput, error) {
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	return handoff.CheckDeployment(ctx, a.kube, input)
}

func main() {
	framework.NewServer().RegisterRestoreItemAction("migration.vks.example/check-deployment", func(logrus.FieldLogger) (any, error) {
		cfg, err := rest.InClusterConfig()
		if err != nil {
			return nil, err
		}
		kube, err := client.NewForConfig(cfg)
		return &action{kube}, err
	}).Serve()
}
