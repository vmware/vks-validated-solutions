package main

import (
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"log"
	"os"
	"os/signal"
	"syscall"
	"time"

	meta "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/util/validation"
	"k8s.io/client-go/dynamic"
	client "k8s.io/client-go/kubernetes/typed/core/v1"
	"k8s.io/client-go/rest"
	"k8s.io/client-go/tools/clientcmd"

	"vks-migrations/fcd-handoff/internal/handoff"
)

func config(path, name string, local bool) (*rest.Config, error) {
	if local && path == "" && name == "" {
		return rest.InClusterConfig()
	}
	if path == "" || name == "" {
		return nil, fmt.Errorf("both kubeconfig and explicit context are required")
	}
	raw, err := clientcmd.LoadFromFile(path)
	if err != nil {
		return nil, err
	}
	if raw.Contexts[name] == nil {
		return nil, fmt.Errorf("unknown context %q", name)
	}
	return clientcmd.NewNonInteractiveClientConfig(*raw, name, &clientcmd.ConfigOverrides{}, nil).ClientConfig()
}

func main() {
	host := flag.String("supervisor-namespace", "", "Supervisor hosting namespace containing handoff requests")
	target := flag.String("vks-namespace", "", "permitted VKS application namespace")
	velero := flag.String("velero-namespace", "velero", "Velero installation namespace on VKS")
	supFile := flag.String("supervisor-kubeconfig", "", "Supervisor kubeconfig (defaults to in-cluster identity)")
	supCtx := flag.String("supervisor-context", "", "explicit Supervisor context when using a file")
	vksFile := flag.String("vks-kubeconfig", "", "destination VKS kubeconfig")
	vksCtx := flag.String("vks-context", "", "explicit VKS context")
	once := flag.Bool("verify-stdin", false, "verify one JSON handoff on stdin, write its restore draft and exit")
	flag.Parse()
	for _, ns := range []string{*host, *target, *velero} {
		if len(validation.IsDNS1123Label(ns)) != 0 {
			log.Fatal("valid Supervisor, VKS and Velero namespaces are required")
		}
	}
	sc, err := config(*supFile, *supCtx, true)
	if err != nil {
		log.Fatal(err)
	}
	vc, err := config(*vksFile, *vksCtx, false)
	if err != nil {
		log.Fatal(err)
	}
	sc.Timeout, vc.Timeout = 10*time.Second, 10*time.Second
	supervisor, err := client.NewForConfig(sc)
	if err != nil {
		log.Fatal(err)
	}
	destination, err := client.NewForConfig(vc)
	if err != nil {
		log.Fatal(err)
	}
	if *once {
		var request unstructured.Unstructured
		if err := json.NewDecoder(os.Stdin).Decode(&request); err != nil {
			log.Fatal(err)
		}
		if request.GetNamespace() != *host || request.GetKind() != "FCDHandoff" || request.GetAPIVersion() != "migration.vks.example/v1alpha1" {
			log.Fatal("expected a handoff in the configured Supervisor namespace")
		}
		ctx, cancel := context.WithTimeout(context.Background(), time.Minute)
		defer cancel()
		draft, err := handoff.Prepare(ctx, &request, supervisor, destination, *target, *velero)
		if err != nil {
			log.Fatal(err)
		}
		if err := json.NewEncoder(os.Stdout).Encode(draft); err != nil {
			log.Fatal(err)
		}
		return
	}
	api, err := dynamic.NewForConfig(sc)
	if err != nil {
		log.Fatal(err)
	}
	requests := api.Resource(handoff.Requests).Namespace(*host)
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	ticker := time.NewTicker(15 * time.Second)
	defer ticker.Stop()
	for {
		opts := meta.ListOptions{Limit: 100}
		for {
			list, err := requests.List(ctx, opts)
			if err != nil {
				log.Printf("list handoffs: %v", err)
				break
			}
			for _, obj := range list.Items {
				err := handoff.Reconcile(ctx, requests, &obj, supervisor, destination, *target, *velero)
				if err != nil {
					log.Printf("update %s/%s: %v", *host, obj.GetName(), err)
				}
			}
			opts.Continue = list.GetContinue()
			if opts.Continue == "" {
				break
			}
		}
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
	}
}
