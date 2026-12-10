plugins {
    kotlin("jvm")
    `maven-publish`
}

group = "io.acme"
version = "0.5.0"

dependencies {
    api(libs.acme.orders.client)
    implementation(libs.jackson)
}
