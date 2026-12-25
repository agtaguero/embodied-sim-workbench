variable "PAYLOAD" {}
variable "ROLE" {}
variable "RUNTIME" {}
variable "EXPORT" {}

target "role" {
  context = "deploy/images"
  dockerfile = "Dockerfile.role"
  contexts = {
    runtime = "docker-image://${RUNTIME}"
    payload = PAYLOAD
  }
  tags = ["localhost/workbench/${ROLE}:candidate"]
  platforms = ["linux/amd64"]
  output = ["type=docker,dest=${EXPORT}"]
  pull = false
}
