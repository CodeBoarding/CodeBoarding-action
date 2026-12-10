plugins {
    kotlin("jvm")
    application
}

val pricingVersion = "2.4.1"

dependencies {
    implementation(project(":inventory-api"))
    implementation(libs.ktor.client.core)
    implementation("com.squareup.okhttp3:okhttp:4.+")
    implementation("org.apache.commons:commons-lang3:3.14.0")
    implementation(libs.kotlinx.coroutines)
    implementation("io.acme:pricing-client:$pricingVersion")
    implementation("io.acme:no-version-dep")
    testImplementation("org.junit.jupiter:junit-jupiter:5.10.2")
}
