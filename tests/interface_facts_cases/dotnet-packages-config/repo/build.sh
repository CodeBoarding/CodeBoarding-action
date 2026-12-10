#!/bin/sh
dotnet tool install --global Cake.Tool --version 4.0.0
nuget restore Legacy.sln
