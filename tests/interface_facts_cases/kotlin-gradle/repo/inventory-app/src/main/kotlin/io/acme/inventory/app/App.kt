@file:JvmName("App")

package io.acme.inventory.app

import io.ktor.client.HttpClient
import io.acme.orders.client.OrderClient as Client
import io.acme.inventory.api.dto.*
import kotlinx.coroutines.runBlocking
import kotlin.collections.List
import java.time.Instant
import okhttp3.OkHttpClient
// import io.fake.LineComment
/* import io.fake.BlockComment */
val raw = """
import io.fake.RawString
"""
val plain = "import io.fake.PlainString"

fun main() = runBlocking { println(Instant.now()) }
