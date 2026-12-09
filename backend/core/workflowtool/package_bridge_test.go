package workflowtool

import (
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"

	"lazymind/core/common/orm"
	"lazymind/core/workflow/executor"
	"lazymind/core/workflow/graphengine"
)

func builtinToolFixture(t *testing.T, transport transportFunc) (*Service, CallInput) {
	t.Helper()
	t.Setenv("LAZYMIND_UPLOAD_ROOT", t.TempDir())
	s, input := workflowToolFixture(t, transport)
	if err := s.DB.AutoMigrate(&orm.WorkflowHumanArtifact{}, &orm.WorkflowSlotOrder{}, &orm.WorkflowEvent{},
		&orm.Conversation{}, &orm.TaskCenterTask{}, &orm.ChatHistory{}); err != nil {
		t.Fatal(err)
	}
	if err := s.DB.Model(&orm.WorkflowResource{}).Where("id = ?", "resource").Updates(map[string]any{
		"source_type": "builtin", "owner_scope": "builtin", "owner_user_id": "", "head_revision_id": "new-head",
	}).Error; err != nil {
		t.Fatal(err)
	}
	var revision orm.WorkflowRevision
	if err := s.DB.First(&revision, "id = ?", "pinned-revision").Error; err != nil {
		t.Fatal(err)
	}
	var graph graphengine.CompiledStateGraph
	if err := json.Unmarshal(revision.CompiledGraph, &graph); err != nil {
		t.Fatal(err)
	}
	node := graph.Nodes["write"]
	node.Outputs, node.RequiredOutputs = []string{"report", "files"}, []string{"report"}
	graph.Nodes["write"] = node
	graph.MaterialTypes = map[string]string{"report": "json", "files": "file"}
	graph.MaterialCardinalities = map[string]string{"report": "single", "files": "single"}
	if err := s.DB.Model(&revision).Updates(map[string]any{"created_by": "system", "compiled_graph": graph.JSON()}).Error; err != nil {
		t.Fatal(err)
	}
	content := []byte("id: portable\nslots:\n  - {id: report, type: json, cardinality: single}\n  - {id: files, type: file, cardinality: single}\n")
	hash := fmt.Sprintf("%x", sha256.Sum256(content))
	if err := s.DB.Create(&orm.WorkflowBlob{Hash: hash, Content: content, Size: int64(len(content))}).Error; err != nil {
		t.Fatal(err)
	}
	if err := s.DB.Model(&orm.WorkflowRevisionEntry{}).Where("revision_id = ? AND path = ?", revision.ID, "workflow.yaml").Update("blob_hash", hash).Error; err != nil {
		t.Fatal(err)
	}
	return s, input
}

func TestBuiltinToolBridgeContextAndAtomicReplay(t *testing.T) {
	var calls atomic.Int32
	s, input := builtinToolFixture(t, func(request *http.Request) (*http.Response, error) {
		calls.Add(1)
		var payload map[string]any
		if err := json.NewDecoder(request.Body).Decode(&payload); err != nil {
			t.Fatal(err)
		}
		envelope := payload["execution_context"].(map[string]any)
		contract := envelope["attempt"].(map[string]any)
		if envelope["source_type"] != "builtin" || contract["workflow_revision"] != "pinned-revision" || contract["attempt_id"] != "attempt" {
			t.Fatalf("missing authoritative context: %+v", envelope)
		}
		if contract["execution_handle"] != nil || contract["metadata"] != nil {
			t.Fatal("private credentials leaked")
		}
		return toolResponse(`{"result":{"status":"ok"},"publications":[{"slot":"report","content_type":"json","seq":999,"value":{"data":{"title":"release"}}}]}`), nil
	})
	for range 2 {
		result, err := s.Call(t.Context(), "owner", "run", "attempt", input)
		if err != nil || result.Error != nil {
			t.Fatalf("call failed: %+v %v", result, err)
		}
		if result.Publications != nil || result.Published || result.NativeBridge {
			t.Fatal("internal transport exposed")
		}
	}
	var artifacts []orm.WorkflowSlotRevision
	if err := s.DB.Find(&artifacts).Error; err != nil {
		t.Fatal(err)
	}
	if calls.Load() != 1 || len(artifacts) != 1 || *artifacts[0].ArtifactSeq != 1 {
		t.Fatalf("replayed publication or trusted remote sequence: calls=%d artifacts=%+v", calls.Load(), artifacts)
	}
	input.CommandID = "second-call"
	if _, err := s.Call(t.Context(), "owner", "run", "attempt", input); err != nil {
		t.Fatal(err)
	}
	if err := s.DB.Order("artifact_seq").Find(&artifacts).Error; err != nil {
		t.Fatal(err)
	}
	if len(artifacts) != 2 || *artifacts[1].ArtifactSeq != 2 {
		t.Fatalf("new calls collided: %+v", artifacts)
	}
}

func TestBuiltinToolBridgeDoesNotUseLegacyImageContextOrReplayPublisher(t *testing.T) {
	var calls atomic.Int32
	s, input := builtinToolFixture(t, func(request *http.Request) (*http.Response, error) {
		calls.Add(1)
		var payload map[string]any
		if err := json.NewDecoder(request.Body).Decode(&payload); err != nil {
			t.Fatal(err)
		}
		if payload["trusted_context"] != nil || payload["execution_context"] == nil {
			t.Fatalf("builtin used legacy image context: %+v", payload)
		}
		return toolResponse(`{"result":{"status":"ok"},"publications":[{"slot":"report","content_type":"json","value":{"data":1}}]}`), nil
	})
	var revision orm.WorkflowRevision
	if err := s.DB.First(&revision, "id = ?", "pinned-revision").Error; err != nil {
		t.Fatal(err)
	}
	var graph graphengine.CompiledStateGraph
	if err := json.Unmarshal(revision.CompiledGraph, &graph); err != nil {
		t.Fatal(err)
	}
	node := graph.Nodes["write"]
	node.Execution.Tools = []graphengine.ExecutionTool{{Name: "classify_image_request", Source: "package"}}
	graph.Nodes["write"] = node
	if err := s.DB.Model(&revision).Update("compiled_graph", graph.JSON()).Error; err != nil {
		t.Fatal(err)
	}
	input.ToolName = "classify_image_request"
	for range 2 {
		result, err := s.Call(t.Context(), "owner", "run", "attempt", input)
		if err != nil || result.Error != nil || result.NativeBridge {
			t.Fatalf("native call or replay failed: %+v %v", result, err)
		}
	}
	if calls.Load() != 1 {
		t.Fatal("receipt replay executed the tool again")
	}
}

func TestBuiltinToolBridgeRejectsUntrustedProvenance(t *testing.T) {
	for _, change := range []map[string]any{{"source_type": "user"}, {"owner_user_id": "owner"}, {"owner_scope": "owner"}} {
		s, input := builtinToolFixture(t, func(request *http.Request) (*http.Response, error) {
			var payload map[string]any
			if err := json.NewDecoder(request.Body).Decode(&payload); err != nil {
				t.Fatal(err)
			}
			if payload["execution_context"] != nil {
				t.Fatal("untrusted resource gained execution authority")
			}
			return toolResponse(`{"result":{"status":"ok"}}`), nil
		})
		if err := s.DB.Model(&orm.WorkflowResource{}).Where("id = ?", "resource").Updates(change).Error; err != nil {
			t.Fatal(err)
		}
		if _, err := s.Call(t.Context(), "owner", "run", "attempt", input); err != nil {
			t.Fatal(err)
		}
	}
}

func TestBuiltinToolBridgeRollbackAndReceiptRecovery(t *testing.T) {
	var calls atomic.Int32
	s, input := builtinToolFixture(t, func(request *http.Request) (*http.Response, error) {
		calls.Add(1)
		return toolResponse(`{"result":{"status":"ok"},"publications":[{"slot":"report","content_type":"json","value":{"data":1}},{"slot":"files","content_type":"file_list","value":{"paths":[{"storage":"inline_base64","name":"ok.txt","content_base64":"aGVsbG8="},{"storage":"inline_base64","name":"bad.txt","content_base64":"invalid!"}]}}]}`), nil
	})
	for range 2 {
		if _, err := s.Call(t.Context(), "owner", "run", "attempt", input); err == nil || !strings.Contains(err.Error(), "inline artifact content is invalid") {
			t.Fatalf("expected second output validation failure, got %v", err)
		}
	}
	var count int64
	if err := s.DB.Model(&orm.WorkflowSlotRevision{}).Count(&count).Error; err != nil {
		t.Fatal(err)
	}
	if count != 0 || calls.Load() != 1 {
		t.Fatalf("partial batch or repeated execution: artifacts=%d calls=%d", count, calls.Load())
	}
	if err := s.DB.Model(&orm.WorkflowEvent{}).Count(&count).Error; err != nil {
		t.Fatal(err)
	}
	if count != 0 {
		t.Fatal("rolled back batch leaked events")
	}
	if err := filepath.Walk(os.Getenv("LAZYMIND_UPLOAD_ROOT"), func(path string, info os.FileInfo, err error) error {
		if err != nil {
			return err
		}
		if !info.IsDir() {
			t.Errorf("rollback leaked file %s", path)
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
}

func TestBuiltinToolBridgeReadsPinnedInputAndRejectsChangedBytes(t *testing.T) {
	s, _ := builtinToolFixture(t, func(*http.Request) (*http.Response, error) { t.Fatal("unexpected tool execution"); return nil, nil })
	content := json.RawMessage(`{"text":"bound input"}`)
	humanID := "input-human"
	if err := s.DB.Create(&orm.WorkflowHumanArtifact{ID: humanID, SessionID: "run", Slot: "brief", ContentType: "text", Value: content}).Error; err != nil {
		t.Fatal(err)
	}
	if err := s.DB.Create(&orm.WorkflowSlotRevision{ID: "input-revision", SessionID: "run", SlotID: "brief", Slot: "brief", Revision: 1, HumanArtifactID: &humanID}).Error; err != nil {
		t.Fatal(err)
	}
	contract := executor.AttemptContext{SessionID: "run", AttemptID: "attempt", StepID: "write", WorkflowRevision: "pinned-revision",
		Inputs: map[string]any{"brief": map[string]any{"source_type": "artifact", "source_revision_id": "input-revision", "content_hash": fmt.Sprintf("sha256:%x", sha256.Sum256(content))}}}
	var revision orm.WorkflowRevision
	if err := s.DB.First(&revision, "id = ?", "pinned-revision").Error; err != nil {
		t.Fatal(err)
	}
	value, err := s.builtinExecutionContext(t.Context(), revision, contract, true)
	if err != nil {
		t.Fatal(err)
	}
	if value["input_values"].(map[string]any)["brief"] == nil {
		t.Fatal("bound input missing")
	}
	if value["params"].(map[string]any)["user_id"] != "owner" {
		t.Fatal("owner context missing")
	}
	if err := s.DB.Model(&orm.WorkflowHumanArtifact{}).Where("id = ?", humanID).Update("value", json.RawMessage(`{"text":"changed"}`)).Error; err != nil {
		t.Fatal(err)
	}
	if _, err := s.builtinExecutionContext(t.Context(), revision, contract, true); err == nil || !strings.Contains(err.Error(), "ATTEMPT_INPUT_CHANGED") {
		t.Fatalf("changed bytes accepted: %v", err)
	}
	// A resource that still says builtin is insufficient for an edited revision.
	revision.CreatedBy = "owner"
	if value, err := s.builtinExecutionContext(t.Context(), revision, contract, false); err != nil || value != nil {
		t.Fatalf("edited revision trusted: %+v %v", value, err)
	}
}

func TestBuiltinToolBridgeStopsBeforePublication(t *testing.T) {
	var service *Service
	s, input := builtinToolFixture(t, func(request *http.Request) (*http.Response, error) {
		if err := service.DB.Model(&orm.WorkflowSessionStep{}).Where("id = ?", "attempt").Update("lease_token", "new-lease").Error; err != nil {
			t.Fatal(err)
		}
		return toolResponse(`{"result":{"status":"ok"},"publications":[{"slot":"report","content_type":"json","value":{"data":1}}]}`), nil
	})
	service = s
	result, err := s.Call(t.Context(), "owner", "run", "attempt", input)
	if err != nil || result.Error == nil || result.Error.Code != "EXECUTION_FENCED" {
		t.Fatalf("revoked result delivered: %+v %v", result, err)
	}
	var count int64
	if err := s.DB.Model(&orm.WorkflowSlotRevision{}).Count(&count).Error; err != nil {
		t.Fatal(err)
	}
	if count != 0 {
		t.Fatal("revoked tool published artifacts")
	}
}

func TestBuiltinToolBridgeFileListPublication(t *testing.T) {
	s, input := builtinToolFixture(t, func(request *http.Request) (*http.Response, error) {
		return toolResponse(`{"result":{"status":"ok"},"publications":[{"slot":"files","content_type":"file_list","value":{"paths":[{"storage":"inline_base64","name":"report.txt","content_base64":"aGVsbG8="}]}}]}`), nil
	})
	result, err := s.Call(t.Context(), "owner", "run", "attempt", input)
	if err != nil || result.Error != nil {
		t.Fatalf("file list publication failed: %+v %v", result, err)
	}
	var count int64
	if err := s.DB.Model(&orm.WorkflowSlotRevision{}).Count(&count).Error; err != nil || count != 1 {
		t.Fatalf("file missing: %d %v", count, err)
	}
}

func TestBuiltinToolBridgeConcurrentCallsAllocateUniqueSequences(t *testing.T) {
	var reached sync.WaitGroup
	reached.Add(2)
	s, input := builtinToolFixture(t, func(request *http.Request) (*http.Response, error) {
		reached.Done()
		reached.Wait()
		return toolResponse(`{"result":{"status":"ok"},"publications":[{"slot":"report","content_type":"json","seq":1,"value":{"data":1}}]}`), nil
	})
	results := make(chan error, 2)
	for _, id := range []string{"one", "two"} {
		call := input
		call.CommandID = id
		go func() {
			result, err := s.Call(t.Context(), "owner", "run", "attempt", call)
			if err == nil && result.Error != nil {
				err = result.Error
			}
			results <- err
		}()
	}
	for range 2 {
		if err := <-results; err != nil {
			t.Fatal(err)
		}
	}
	var revisions []orm.WorkflowSlotRevision
	if err := s.DB.Order("artifact_seq").Find(&revisions).Error; err != nil {
		t.Fatal(err)
	}
	if len(revisions) != 2 || *revisions[0].ArtifactSeq != 1 || *revisions[1].ArtifactSeq != 2 {
		t.Fatalf("concurrent publications collided: %+v", revisions)
	}
}
