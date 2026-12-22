locals {
  model_name = "qwen2.5-1.5b-instruct"
  model_file = "qwen2.5-1.5b-instruct-q4_k_m.gguf"
  model_url  = "https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct-GGUF/resolve/91cad51170dc346986eccefdc2dd33a9da36ead9/${local.model_file}"
  model_sha  = "6a1a2eb6d15622bf3c96857206351ba97e1af16c30d7a74ee38970e434e9407e"
}

resource "kubernetes_deployment_v1" "llama_cpp" {
  metadata {
    name      = "llama-cpp"
    namespace = kubernetes_namespace_v1.agentsvc.metadata[0].name
  }

  spec {
    replicas                  = 1
    progress_deadline_seconds = 3000
    strategy {
      type = "Recreate"
    }

    selector {
      match_labels = { app = "llama-cpp" }
    }

    template {
      metadata {
        labels = { app = "llama-cpp" }
      }

      spec {
        automount_service_account_token = false

        security_context {
          run_as_non_root = true
          run_as_user     = 10001
          run_as_group    = 10001
          fs_group        = 10001
        }

        volume {
          name = "model"
          empty_dir {}
        }

        init_container {
          name    = "download-model"
          image   = "docker.io/curlimages/curl@sha256:935d9100e9ba842cdb060de42472c7ca90cfe9a7c96e4dacb55e79e560b3ff40"
          command = ["/bin/sh", "-ec"]
          args = [<<-SCRIPT
            cd /models
            curl --fail --silent --show-error --location --retry 3 --connect-timeout 10 \
              --output '${local.model_file}' '${local.model_url}'
            echo '${local.model_sha}  ${local.model_file}' | sha256sum -c -
          SCRIPT
          ]

          volume_mount {
            name       = "model"
            mount_path = "/models"
          }
        }

        container {
          name  = "llama-cpp"
          image = "ghcr.io/ggml-org/llama.cpp@sha256:2819eb6e66a3748779389ee00ad9fa3b70671db6f066fa259931b732b5e72c10"
          args = [
            "--model", "/models/${local.model_file}", "--alias", local.model_name,
            "--host", "0.0.0.0", "--port", "8080", "--jinja",
            "--ctx-size", "2048", "--parallel", "1", "--threads", "4",
          ]

          volume_mount {
            name       = "model"
            mount_path = "/models"
            read_only  = true
          }

          port {
            container_port = 8080
          }

          resources {
            requests = { cpu = "1" }
            limits   = { cpu = "4", memory = "3Gi" }
          }

          readiness_probe {
            http_get {
              path = "/health"
              port = 8080
            }
          }
        }
      }
    }
  }

  wait_for_rollout = true

  timeouts {
    create = "55m"
    update = "55m"
  }
}

resource "kubernetes_service_v1" "llama_cpp" {
  metadata {
    name      = "llama-cpp"
    namespace = kubernetes_namespace_v1.agentsvc.metadata[0].name
  }

  spec {
    type     = "ClusterIP"
    selector = { app = "llama-cpp" }

    port {
      port        = 8080
      target_port = 8080
    }
  }
}
