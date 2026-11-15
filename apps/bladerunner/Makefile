# Copyright 2026 Freiquell e.V., Fichtestraße 1-4, 08451 Crimmitschau, GERMANY www.rimbaud.io
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

CXX ?= g++
CXXFLAGS ?= -std=c++17 -O2 -Wall -Wextra -Wno-unused-parameter -I../../third_party -I../matrix/desk/src
LDFLAGS ?= -lX11 -lssl -lcrypto

BIN = rimbaud-bladerunner

.PHONY: all clean

all: $(BIN)

$(BIN): src/main.cpp ../matrix/desk/src/https.cpp ../matrix/desk/src/https.hpp
	$(CXX) $(CXXFLAGS) -o $@ src/main.cpp ../matrix/desk/src/https.cpp $(LDFLAGS)

clean:
	rm -f $(BIN)
