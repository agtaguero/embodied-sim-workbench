variable "BASE_OCI" { default = ".local/m11/base" }
variable "WHEELS" { default = ".local/m11/wheels" }
variable "SOURCES" { default = ".local/m11/src" }

target "dev" {
  context = "deploy/images"
  dockerfile = "Dockerfile.contracts"
  contexts = {
    pythonbase = "oci-layout://${BASE_OCI}@sha256:e8c69d86735f6df3efa06b324694fe51f0422785f83a3bd463052636c2421944"
    wheels = WHEELS
  }
  platforms = ["linux/amd64"]
  target = "dev"
  tags = ["workbench-contracts:dev"]
}

target "readback" {
  inherits = ["dev"]
  contexts = { upstream = SOURCES }
  target = "readback"
  tags = ["workbench-contracts:readback"]
}

variable "REQUEST_WHEELS" { default = ".local/m12/wh" }

target "requests" {
  inherits = ["dev"]
  contexts = {
    pgbase = "docker-image://localhost/workbench-postgres:76500a7555b1"
    requestwheels = REQUEST_WHEELS
  }
  target = "requests"
  tags = ["workbench-contracts:requests"]
}

variable "OPERATIONS_PACKAGES" { default = ".local/operations/packages" }
variable "OPERATIONS_SOURCE" { default = ".local/operations/source" }

target "operations" {
  context = "deploy/images"
  dockerfile = "Dockerfile.operations"
  contexts = {
    runtime = "target:requests"
    pgbase = "docker-image://localhost/workbench-postgres:76500a7555b1"
    packages = OPERATIONS_PACKAGES
    source = OPERATIONS_SOURCE
  }
  platforms = ["linux/amd64"]
  tags = ["localhost/workbench-operations:candidate"]
}
