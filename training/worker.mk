# Loaded after the generated game Makefile. Only the transport is replaced.
.PHONY: training-worker
training-worker: $(filter-out %SnapshotBridge.$(OBJEXT),$(chromium_bsu_OBJECTS)) $(ROOT)/training/worker.cpp
	$(CXX) $(DEFS) $(DEFAULT_INCLUDES) $(chromium_bsu_CPPFLAGS) $(CPPFLAGS) \
	    $(CXXFLAGS) -std=c++17 -I. -o "$(ROOT)/build/training/worker" \
	    $^ $(LDFLAGS) $(chromium_bsu_LDADD) $(LIBS)
