resource "kubernetes_deployment_v1" "jaeger" {
  metadata {
    name      = "jaeger"
    namespace = kubernetes_namespace_v1.agentsvc.metadata[0].name
  }

  spec {
    replicas = 1

    selector {
      match_labels = { app = "jaeger" }
    }

    template {
      metadata {
        labels = { app = "jaeger" }
      }

      spec {
        automount_service_account_token = false

        security_context {
          run_as_non_root = true
          run_as_user     = 10001
          run_as_group    = 10001
        }

        container {
          name  = "jaeger"
          image = "docker.io/jaegertracing/jaeger@sha256:8c593d8048d86334eb52dba26633b6c846b8ecbe5c22905702c932ae97baeb42"

          port {
            name           = "otlp-http"
            container_port = 4318
          }

          port {
            name           = "ui"
            container_port = 16686
          }

          readiness_probe {
            tcp_socket {
              port = 4318
            }
          }
        }
      }
    }
  }
}

resource "kubernetes_service_v1" "jaeger" {
  metadata {
    name      = "jaeger"
    namespace = kubernetes_namespace_v1.agentsvc.metadata[0].name
  }

  spec {
    type     = "ClusterIP"
    selector = { app = "jaeger" }

    port {
      name        = "otlp-http"
      port        = 4318
      target_port = "otlp-http"
    }

    port {
      name        = "ui"
      port        = 16686
      target_port = "ui"
    }
  }
}
