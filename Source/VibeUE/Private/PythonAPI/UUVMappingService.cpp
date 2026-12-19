// Copyright Buckley Builds LLC 2026 All Rights Reserved.

#include "PythonAPI/UUVMappingService.h"
#include "Utils/VibeUEPIEGuard.h"
#include "Utils/VibeUEToolError.h"

#include "Engine/StaticMesh.h"
#include "Engine/SkeletalMesh.h"
#include "Rendering/SkeletalMeshLODModel.h"
#include "Rendering/SkeletalMeshModel.h"
#include "AssetCompilingManager.h"
#include "ScopedTransaction.h"
#include "MeshUVChannelInfo.h"
#include "MeshDescription.h"
#include "StaticMeshAttributes.h"
#include "StaticMeshDescription.h"
#include "StaticMeshOperations.h"
#include "UVMapSettings.h"
#include "EditorAssetLibrary.h"
#include "Editor.h"
#include "UObject/Package.h"
#include "Misc/Paths.h"
#include "HAL/FileManager.h"
#include "Misc/FileHelper.h"
#include "IImageWrapper.h"
#include "IImageWrapperModule.h"
#include "Modules/ModuleManager.h"

DEFINE_LOG_CATEGORY_STATIC(LogVibeUVMapping, Log, All);

// =================================================================
// Result helpers
// =================================================================

FUVMappingResult UUVMappingService::MakeFailure(const FString& MeshPath, const FString& Message)
{
	FUVMappingResult Result;
	Result.bSuccess = false;
	Result.MeshPath = MeshPath;
	Result.Message = Message;
	UE_LOG(LogVibeUVMapping, Warning, TEXT("UVMappingService failure on %s: %s"), *MeshPath, *Message);
	return Result;
}

FUVMappingResult UUVMappingService::MakeSuccess(const FString& MeshPath, const FString& Message)
{
	FUVMappingResult Result;
	Result.bSuccess = true;
	Result.MeshPath = MeshPath;
	Result.Message = Message;
	return Result;
}

// =================================================================
// Asset loading
// =================================================================

UStaticMesh* UUVMappingService::LoadStaticMeshAsset(const FString& MeshPath)
{
	UObject* Loaded = VibeUE::LoadAssetAnyState(MeshPath);
	return Cast<UStaticMesh>(Loaded);
}

USkeletalMesh* UUVMappingService::LoadSkeletalMeshAsset(const FString& MeshPath)
{
	UObject* Loaded = VibeUE::LoadAssetAnyState(MeshPath);
	return Cast<USkeletalMesh>(Loaded);
}

bool UUVMappingService::IsStaticMeshPath(const FString& MeshPath)
{
	UObject* Loaded = VibeUE::LoadAssetAnyState(MeshPath);
	return Loaded != nullptr && Loaded->IsA<UStaticMesh>();
}

FMeshDescription* UUVMappingService::GetStaticMeshDescription(UStaticMesh* Mesh, int32 LODIndex)
{
	if (!Mesh) return nullptr;
	if (LODIndex < 0 || LODIndex >= Mesh->GetNumSourceModels()) return nullptr;
	return Mesh->GetMeshDescription(LODIndex);
}

void UUVMappingService::CommitStaticMeshDescription(UStaticMesh* Mesh, int32 LODIndex)
{
	if (!Mesh) return;

	UStaticMesh::FCommitMeshDescriptionParams Params;
	Params.bMarkPackageDirty = true;
	Params.bUseHashAsGuid = false;
	Mesh->CommitMeshDescription(LODIndex, Params);

	Mesh->PostEditChange();
	Mesh->MarkPackageDirty();
}

int32 UUVMappingService::GetStaticMeshNumUVChannels(const UStaticMesh* Mesh, int32 LODIndex)
{
	if (!Mesh) return 0;
	if (LODIndex < 0 || LODIndex >= Mesh->GetNumSourceModels()) return 0;

	UStaticMesh* MutableMesh = const_cast<UStaticMesh*>(Mesh);
	const FMeshDescription* MeshDesc = MutableMesh->GetMeshDescription(LODIndex);
	if (!MeshDesc) return 0;

	FStaticMeshConstAttributes Attrs(*MeshDesc);
	return Attrs.GetVertexInstanceUVs().GetNumChannels();
}

int32 UUVMappingService::GetSkeletalMeshNumUVChannels(const USkeletalMesh* Mesh, int32 LODIndex)
{
	if (!Mesh) return 0;
	const FSkeletalMeshModel* Model = Mesh->GetImportedModel();
	if (!Model || !Model->LODModels.IsValidIndex(LODIndex)) return 0;
	return Model->LODModels[LODIndex].NumTexCoords;
}

// =================================================================
// Stat computation
// =================================================================

namespace
{
	struct FTriUVStats
	{
		FVector2f UV0, UV1, UV2;
		FBox2f Bounds;
		float UVArea = 0.0f;
		float WorldArea = 0.0f;
	};

	static FTriUVStats BuildTriStats(
		const FMeshDescription& MeshDesc,
		const FStaticMeshConstAttributes& Attrs,
		FTriangleID TriID,
		int32 ChannelIndex)
	{
		FTriUVStats Stats;

		TArrayView<const FVertexInstanceID> VIs = MeshDesc.GetTriangleVertexInstances(TriID);
		const auto& UVs = Attrs.GetVertexInstanceUVs();
		const auto& Positions = Attrs.GetVertexPositions();

		Stats.UV0 = UVs.Get(VIs[0], ChannelIndex);
		Stats.UV1 = UVs.Get(VIs[1], ChannelIndex);
		Stats.UV2 = UVs.Get(VIs[2], ChannelIndex);

		Stats.Bounds = FBox2f(ForceInit);
		Stats.Bounds += Stats.UV0;
		Stats.Bounds += Stats.UV1;
		Stats.Bounds += Stats.UV2;

		const FVector2f E1 = Stats.UV1 - Stats.UV0;
		const FVector2f E2 = Stats.UV2 - Stats.UV0;
		Stats.UVArea = 0.5f * FMath::Abs(E1.X * E2.Y - E1.Y * E2.X);

		const FVertexID V0 = MeshDesc.GetVertexInstanceVertex(VIs[0]);
		const FVertexID V1 = MeshDesc.GetVertexInstanceVertex(VIs[1]);
		const FVertexID V2 = MeshDesc.GetVertexInstanceVertex(VIs[2]);
		const FVector3f P0 = Positions[V0];
		const FVector3f P1 = Positions[V1];
		const FVector3f P2 = Positions[V2];
		Stats.WorldArea = 0.5f * FVector3f::CrossProduct(P1 - P0, P2 - P0).Size();

		return Stats;
	}

	static bool BoundsOverlap(const FBox2f& A, const FBox2f& B)
	{
		return !(A.Max.X < B.Min.X || B.Max.X < A.Min.X ||
		         A.Max.Y < B.Min.Y || B.Max.Y < A.Min.Y);
	}
}

void UUVMappingService::ComputeChannelStats(
	const FMeshDescription& MeshDesc,
	int32 ChannelIndex,
	FUVChannelInfo& OutInfo)
{
	FStaticMeshConstAttributes Attrs(MeshDesc);
	const auto& UVs = Attrs.GetVertexInstanceUVs();

	OutInfo.ChannelIndex = ChannelIndex;
	OutInfo.VertexInstanceCount = MeshDesc.VertexInstances().Num();
	OutInfo.TriangleCount = MeshDesc.Triangles().Num();

	if (ChannelIndex < 0 || ChannelIndex >= UVs.GetNumChannels())
	{
		return;
	}

	// UV bounds + in-unit-square fraction
	FBox2f Bounds(ForceInit);
	int32 InUnitSquare = 0;
	int32 TotalUVs = 0;
	for (FVertexInstanceID VI : MeshDesc.VertexInstances().GetElementIDs())
	{
		const FVector2f UV = UVs.Get(VI, ChannelIndex);
		Bounds += UV;
		++TotalUVs;
		if (UV.X >= 0.0f && UV.X <= 1.0f && UV.Y >= 0.0f && UV.Y <= 1.0f)
		{
			++InUnitSquare;
		}
	}

	if (TotalUVs > 0)
	{
		OutInfo.MinU = Bounds.Min.X;
		OutInfo.MinV = Bounds.Min.Y;
		OutInfo.MaxU = Bounds.Max.X;
		OutInfo.MaxV = Bounds.Max.Y;
		OutInfo.InUnitSquarePercent = 100.0f * static_cast<float>(InUnitSquare) / static_cast<float>(TotalUVs);
	}

	// Per-triangle stats (overlap heuristic + texel density)
	TArray<FTriUVStats> Tris;
	Tris.Reserve(OutInfo.TriangleCount);
	for (FTriangleID TriID : MeshDesc.Triangles().GetElementIDs())
	{
		Tris.Add(BuildTriStats(MeshDesc, Attrs, TriID, ChannelIndex));
	}

	// AABB-overlap heuristic. O(N^2) but capped at 5000 triangles to stay snappy;
	// beyond that we report -1 to mean "skipped (mesh too large)".
	const int32 OverlapCap = 5000;
	if (Tris.Num() > 0 && Tris.Num() <= OverlapCap)
	{
		TBitArray<> Overlapping(false, Tris.Num());
		for (int32 i = 0; i < Tris.Num(); ++i)
		{
			for (int32 j = i + 1; j < Tris.Num(); ++j)
			{
				if (BoundsOverlap(Tris[i].Bounds, Tris[j].Bounds))
				{
					Overlapping[i] = true;
					Overlapping[j] = true;
				}
			}
		}
		int32 OverlapCount = 0;
		for (TBitArray<>::FConstIterator It(Overlapping); It; ++It)
		{
			if (It.GetValue()) ++OverlapCount;
		}
		OutInfo.OverlapPercent = 100.0f * static_cast<float>(OverlapCount) / static_cast<float>(Tris.Num());
	}
	else if (Tris.Num() > OverlapCap)
	{
		OutInfo.OverlapPercent = -1.0f;
	}

	// Texel density at 1024px reference: density = sqrt((uv_area * 1024^2) / world_area)
	double TotalDensity = 0.0;
	int32 DensitySamples = 0;
	for (const FTriUVStats& T : Tris)
	{
		if (T.WorldArea > KINDA_SMALL_NUMBER && T.UVArea > KINDA_SMALL_NUMBER)
		{
			const double D = FMath::Sqrt((T.UVArea * 1024.0 * 1024.0) / T.WorldArea);
			TotalDensity += D;
			++DensitySamples;
		}
	}
	if (DensitySamples > 0)
	{
		OutInfo.TexelDensity1k = static_cast<float>(TotalDensity / DensitySamples);
	}
}

FUVMappingResult UUVMappingService::PackUVs(
	const FString& MeshPath,
	int32 LODIndex,
	int32 ChannelIndex,
	float PaddingPercent)
{
	VIBEUE_REFUSE_ASSET_WRITE_DURING_PIE("UVMappingService.pack_u_vs");
	UStaticMesh* StaticMesh = LoadStaticMeshAsset(MeshPath);
	if (!StaticMesh) return MakeFailure(MeshPath, TEXT("StaticMesh not found"));

	FMeshDescription* MeshDesc = GetStaticMeshDescription(StaticMesh, LODIndex);
	if (!MeshDesc) return MakeFailure(MeshPath, FString::Printf(TEXT("LOD %d has no mesh description"), LODIndex));

	FStaticMeshAttributes Attrs(*MeshDesc);
	if (ChannelIndex < 0 || ChannelIndex >= Attrs.GetVertexInstanceUVs().GetNumChannels())
	{
		return MakeFailure(MeshPath, FString::Printf(TEXT("Channel %d out of range"), ChannelIndex));
	}

	auto UVs = Attrs.GetVertexInstanceUVs();

	// Compute current UV bounds.
	FBox2f Bounds(ForceInit);
	int32 Count = 0;
	for (FVertexInstanceID VI : MeshDesc->VertexInstances().GetElementIDs())
	{
		Bounds += UVs.Get(VI, ChannelIndex);
		++Count;
	}
	if (Count == 0) return MakeFailure(MeshPath, TEXT("No vertex instances on this LOD"));

	const FVector2f Extent = Bounds.GetSize();
	if (Extent.X < KINDA_SMALL_NUMBER || Extent.Y < KINDA_SMALL_NUMBER)
	{
		return MakeFailure(MeshPath, TEXT("UV bounds are degenerate; nothing to pack"));
	}

	// Fit-to-square with padding. This is a "tight repack" without true island detection;
	// for full island shelf-packing, run auto_unwrap_uvs with Box projection first.
	const float Pad = FMath::Clamp(PaddingPercent, 0.0f, 25.0f) / 100.0f;
	const float TargetExtent = 1.0f - 2.0f * Pad;
	const float Scale = TargetExtent / FMath::Max(Extent.X, Extent.Y);

	StaticMesh->Modify();
	for (FVertexInstanceID VI : MeshDesc->VertexInstances().GetElementIDs())
	{
		const FVector2f UV = UVs.Get(VI, ChannelIndex);
		FVector2f Packed = (UV - Bounds.Min) * Scale + FVector2f(Pad, Pad);
		UVs.Set(VI, ChannelIndex, Packed);
	}

	CommitStaticMeshDescription(StaticMesh, LODIndex);
	return MakeSuccess(MeshPath, FString::Printf(
		TEXT("Packed channel %d on LOD %d into [%.3f, %.3f]^2 (scale %.4f)"),
		ChannelIndex, LODIndex, Pad, 1.0f - Pad, Scale));
}

// =================================================================
// Per-region selection & transform
// =================================================================

namespace
{
	static FVector3f NormalizedAxis(float X, float Y, float Z)
	{
		FVector3f Axis(X, Y, Z);
		const float Sq = Axis.SizeSquared();
		if (Sq < KINDA_SMALL_NUMBER) return FVector3f(0.0f, 0.0f, 1.0f);
		return Axis * FMath::InvSqrt(Sq);
	}

	static void ApplyAffine(FVector2f& UV, float ScaleU, float ScaleV, float CosR, float SinR, float OffsetU, float OffsetV)
	{
		UV.X *= ScaleU;
		UV.Y *= ScaleV;
		const float Rx = UV.X * CosR - UV.Y * SinR;
		const float Ry = UV.X * SinR + UV.Y * CosR;
		UV.X = Rx + OffsetU;
		UV.Y = Ry + OffsetV;
	}
}

int32 UUVMappingService::CountVerticesByNormal(
	const FString& MeshPath,
	int32 LODIndex,
	float AxisX, float AxisY, float AxisZ,
	float MinDot, float MaxDot)
{
	UStaticMesh* StaticMesh = LoadStaticMeshAsset(MeshPath);
	if (!StaticMesh) return 0;

	FMeshDescription* MeshDesc = GetStaticMeshDescription(StaticMesh, LODIndex);
	if (!MeshDesc) return 0;

	FStaticMeshConstAttributes Attrs(*MeshDesc);
	const auto& Normals = Attrs.GetVertexInstanceNormals();
	const FVector3f Axis = NormalizedAxis(AxisX, AxisY, AxisZ);

	int32 Count = 0;
	for (FVertexInstanceID VI : MeshDesc->VertexInstances().GetElementIDs())
	{
		const FVector3f N = Normals[VI].GetSafeNormal();
		const float Dot = FVector3f::DotProduct(N, Axis);
		if (Dot >= MinDot && Dot <= MaxDot)
		{
			++Count;
		}
	}
	return Count;
}

FUVMappingResult UUVMappingService::TransformUVsByNormal(
	const FString& MeshPath,
	int32 LODIndex,
	int32 ChannelIndex,
	float AxisX, float AxisY, float AxisZ,
	float MinDot, float MaxDot,
	float ScaleU, float ScaleV,
	float RotationDegrees,
	float OffsetU, float OffsetV)
{
	VIBEUE_REFUSE_ASSET_WRITE_DURING_PIE("UVMappingService.transform_u_vs_by_normal");
	UStaticMesh* StaticMesh = LoadStaticMeshAsset(MeshPath);
	if (!StaticMesh) return MakeFailure(MeshPath, TEXT("StaticMesh not found"));

	FMeshDescription* MeshDesc = GetStaticMeshDescription(StaticMesh, LODIndex);
	if (!MeshDesc) return MakeFailure(MeshPath, FString::Printf(TEXT("LOD %d has no mesh description"), LODIndex));

	FStaticMeshAttributes Attrs(*MeshDesc);
	if (ChannelIndex < 0 || ChannelIndex >= Attrs.GetVertexInstanceUVs().GetNumChannels())
	{
		return MakeFailure(MeshPath, FString::Printf(TEXT("Channel %d out of range"), ChannelIndex));
	}

	const FVector3f Axis = NormalizedAxis(AxisX, AxisY, AxisZ);
	const float CosR = FMath::Cos(FMath::DegreesToRadians(RotationDegrees));
	const float SinR = FMath::Sin(FMath::DegreesToRadians(RotationDegrees));

	StaticMesh->Modify();
	auto UVs = Attrs.GetVertexInstanceUVs();
	const auto& Normals = Attrs.GetVertexInstanceNormals();

	int32 Touched = 0;
	for (FVertexInstanceID VI : MeshDesc->VertexInstances().GetElementIDs())
	{
		const FVector3f N = Normals[VI].GetSafeNormal();
		const float Dot = FVector3f::DotProduct(N, Axis);
		if (Dot >= MinDot && Dot <= MaxDot)
		{
			FVector2f UV = UVs.Get(VI, ChannelIndex);
			ApplyAffine(UV, ScaleU, ScaleV, CosR, SinR, OffsetU, OffsetV);
			UVs.Set(VI, ChannelIndex, UV);
			++Touched;
		}
	}

	if (Touched == 0)
	{
		// Don't dirty / rebuild for nothing.
		return MakeFailure(MeshPath, FString::Printf(
			TEXT("No vertex instances matched normal filter axis=(%.2f,%.2f,%.2f) dot in [%.2f, %.2f]"),
			Axis.X, Axis.Y, Axis.Z, MinDot, MaxDot));
	}

	CommitStaticMeshDescription(StaticMesh, LODIndex);
	return MakeSuccess(MeshPath, FString::Printf(
		TEXT("Transformed %d vertex instances on LOD %d ch %d (axis=(%.2f,%.2f,%.2f) dot in [%.2f, %.2f] scale %.2f,%.2f rot %.1f offset %.2f,%.2f)"),
		Touched, LODIndex, ChannelIndex, Axis.X, Axis.Y, Axis.Z, MinDot, MaxDot,
		ScaleU, ScaleV, RotationDegrees, OffsetU, OffsetV));
}

TArray<FString> UUVMappingService::ListPolygonGroups(const FString& MeshPath, int32 LODIndex)
{
	TArray<FString> Result;
	UStaticMesh* StaticMesh = LoadStaticMeshAsset(MeshPath);
	if (!StaticMesh) return Result;

	FMeshDescription* MeshDesc = GetStaticMeshDescription(StaticMesh, LODIndex);
	if (!MeshDesc) return Result;

	FStaticMeshConstAttributes Attrs(*MeshDesc);
	const auto& SlotNames = Attrs.GetPolygonGroupMaterialSlotNames();
	for (FPolygonGroupID PGID : MeshDesc->PolygonGroups().GetElementIDs())
	{
		const FName SlotName = SlotNames[PGID];
		Result.Add(SlotName == NAME_None
			? FString::Printf(TEXT("PolygonGroup_%d"), PGID.GetValue())
			: SlotName.ToString());
	}
	return Result;
}

FUVMappingResult UUVMappingService::TransformUVsByPolygonGroup(
	const FString& MeshPath,
	int32 LODIndex,
	int32 ChannelIndex,
	const FString& PolygonGroupName,
	float ScaleU, float ScaleV,
	float RotationDegrees,
	float OffsetU, float OffsetV)
{
	VIBEUE_REFUSE_ASSET_WRITE_DURING_PIE("UVMappingService.transform_u_vs_by_polygon_group");
	if (PolygonGroupName.IsEmpty())
	{
		return MakeFailure(MeshPath, TEXT("PolygonGroupName must not be empty"));
	}

	UStaticMesh* StaticMesh = LoadStaticMeshAsset(MeshPath);
	if (!StaticMesh) return MakeFailure(MeshPath, TEXT("StaticMesh not found"));

	FMeshDescription* MeshDesc = GetStaticMeshDescription(StaticMesh, LODIndex);
	if (!MeshDesc) return MakeFailure(MeshPath, FString::Printf(TEXT("LOD %d has no mesh description"), LODIndex));

	FStaticMeshAttributes Attrs(*MeshDesc);
	if (ChannelIndex < 0 || ChannelIndex >= Attrs.GetVertexInstanceUVs().GetNumChannels())
	{
		return MakeFailure(MeshPath, FString::Printf(TEXT("Channel %d out of range"), ChannelIndex));
	}

	// Resolve target polygon group by name (or by "PolygonGroup_<n>" fallback).
	const auto& SlotNames = Attrs.GetPolygonGroupMaterialSlotNames();
	FPolygonGroupID TargetPGID = FPolygonGroupID(INDEX_NONE);
	for (FPolygonGroupID PGID : MeshDesc->PolygonGroups().GetElementIDs())
	{
		if (SlotNames[PGID].ToString().Equals(PolygonGroupName, ESearchCase::IgnoreCase))
		{
			TargetPGID = PGID;
			break;
		}
	}
	if (TargetPGID == FPolygonGroupID(INDEX_NONE) && PolygonGroupName.StartsWith(TEXT("PolygonGroup_")))
	{
		const int32 Idx = FCString::Atoi(*PolygonGroupName.RightChop(13));
		if (MeshDesc->PolygonGroups().IsValid(FPolygonGroupID(Idx)))
		{
			TargetPGID = FPolygonGroupID(Idx);
		}
	}
	if (TargetPGID == FPolygonGroupID(INDEX_NONE))
	{
		return MakeFailure(MeshPath, FString::Printf(
			TEXT("Polygon group '%s' not found. Use ListPolygonGroups to discover."), *PolygonGroupName));
	}

	const float CosR = FMath::Cos(FMath::DegreesToRadians(RotationDegrees));
	const float SinR = FMath::Sin(FMath::DegreesToRadians(RotationDegrees));

	StaticMesh->Modify();
	auto UVs = Attrs.GetVertexInstanceUVs();

	// Collect unique vertex instances belonging to triangles in the target group, then transform once each.
	TSet<FVertexInstanceID> Selected;
	for (FTriangleID TID : MeshDesc->Triangles().GetElementIDs())
	{
		if (MeshDesc->GetTrianglePolygonGroup(TID) != TargetPGID) continue;
		for (FVertexInstanceID VI : MeshDesc->GetTriangleVertexInstances(TID))
		{
			Selected.Add(VI);
		}
	}

	if (Selected.Num() == 0)
	{
		return MakeFailure(MeshPath, FString::Printf(TEXT("Polygon group '%s' has no triangles"), *PolygonGroupName));
	}

	for (FVertexInstanceID VI : Selected)
	{
		FVector2f UV = UVs.Get(VI, ChannelIndex);
		ApplyAffine(UV, ScaleU, ScaleV, CosR, SinR, OffsetU, OffsetV);
		UVs.Set(VI, ChannelIndex, UV);
	}

	CommitStaticMeshDescription(StaticMesh, LODIndex);
	return MakeSuccess(MeshPath, FString::Printf(
		TEXT("Transformed %d vertex instances in polygon group '%s' on LOD %d ch %d"),
		Selected.Num(), *PolygonGroupName, LODIndex, ChannelIndex));
}

// =================================================================
// UV Island detection (union-find)
// =================================================================

namespace
{
	// Union-find over a contiguous index range.
	struct FDSU
	{
		TArray<int32> Parent;
		TArray<int32> Rank;
		void Init(int32 N)
		{
			Parent.SetNumUninitialized(N);
			Rank.SetNumZeroed(N);
			for (int32 i = 0; i < N; ++i) Parent[i] = i;
		}
		int32 Find(int32 X)
		{
			while (Parent[X] != X)
			{
				Parent[X] = Parent[Parent[X]];
				X = Parent[X];
			}
			return X;
		}
		void Union(int32 A, int32 B)
		{
			int32 RA = Find(A), RB = Find(B);
			if (RA == RB) return;
			if (Rank[RA] < Rank[RB]) Swap(RA, RB);
			Parent[RB] = RA;
			if (Rank[RA] == Rank[RB]) ++Rank[RA];
		}
	};

	// Build a deterministic island assignment.
	//
	// Algorithm:
	//   1. Map every FVertexInstanceID to a contiguous local index 0..N-1.
	//   2. For each triangle, union its 3 vertex instances (they're trivially in the same UV region).
	//   3. For vertex instances sharing the same FVertexID with matching UVs, union them
	//      (they're stitched across the implicit edge — no UV seam between).
	//   4. Walk vertex instances in element order; assign island ids in the order each
	//      new root is first encountered. This makes ids stable across runs of the same mesh.
	struct FIslandBuild
	{
		TArray<FVertexInstanceID> OrderedVIs;             // contiguous-index -> VI
		TMap<FVertexInstanceID, int32> VIToLocal;          // VI -> contiguous index
		FDSU Dsu;                                          // union-find on contiguous indices
		TMap<int32, int32> RootToIslandId;                 // root index -> stable island id
		TArray<int32> IslandIdByLocal;                     // local index -> island id
	};

	static void BuildIslands(
		const FMeshDescription& MeshDesc,
		int32 ChannelIndex,
		FIslandBuild& Out)
	{
		FStaticMeshConstAttributes Attrs(MeshDesc);
		const auto& UVs = Attrs.GetVertexInstanceUVs();

		const int32 N = MeshDesc.VertexInstances().Num();
		Out.OrderedVIs.Reset();
		Out.OrderedVIs.Reserve(N);
		Out.VIToLocal.Reset();
		Out.VIToLocal.Reserve(N);
		for (FVertexInstanceID VI : MeshDesc.VertexInstances().GetElementIDs())
		{
			Out.VIToLocal.Add(VI, Out.OrderedVIs.Num());
			Out.OrderedVIs.Add(VI);
		}
		Out.Dsu.Init(N);

		// Step A: union vertex instances that share a triangle.
		for (FTriangleID TID : MeshDesc.Triangles().GetElementIDs())
		{
			TArrayView<const FVertexInstanceID> VIs = MeshDesc.GetTriangleVertexInstances(TID);
			const int32 A = Out.VIToLocal[VIs[0]];
			const int32 B = Out.VIToLocal[VIs[1]];
			const int32 C = Out.VIToLocal[VIs[2]];
			Out.Dsu.Union(A, B);
			Out.Dsu.Union(B, C);
		}

		// Step B: union vertex instances on the same vertex with matching UVs (stitched seams).
		// Group by underlying FVertexID, then within a group merge any pair with near-equal UVs.
		TMap<FVertexID, TArray<FVertexInstanceID>> ByVertex;
		ByVertex.Reserve(MeshDesc.Vertices().Num());
		for (FVertexInstanceID VI : MeshDesc.VertexInstances().GetElementIDs())
		{
			ByVertex.FindOrAdd(MeshDesc.GetVertexInstanceVertex(VI)).Add(VI);
		}
		const float UVEpsilonSq = 1e-8f;
		for (auto& Pair : ByVertex)
		{
			const TArray<FVertexInstanceID>& Group = Pair.Value;
			for (int32 i = 0; i < Group.Num(); ++i)
			{
				const FVector2f UVi = UVs.Get(Group[i], ChannelIndex);
				const int32 Li = Out.VIToLocal[Group[i]];
				for (int32 j = i + 1; j < Group.Num(); ++j)
				{
					const FVector2f UVj = UVs.Get(Group[j], ChannelIndex);
					if ((UVi - UVj).SizeSquared() < UVEpsilonSq)
					{
						Out.Dsu.Union(Li, Out.VIToLocal[Group[j]]);
					}
				}
			}
		}

		// Step C: assign deterministic island ids in element-iteration order.
		Out.IslandIdByLocal.SetNumUninitialized(N);
		Out.RootToIslandId.Reset();
		for (int32 Local = 0; Local < N; ++Local)
		{
			const int32 Root = Out.Dsu.Find(Local);
			int32* ExistingId = Out.RootToIslandId.Find(Root);
			Out.IslandIdByLocal[Local] = ExistingId ? *ExistingId : Out.RootToIslandId.Add(Root, Out.RootToIslandId.Num());
		}
	}
}

TArray<FUVIslandInfo> UUVMappingService::IdentifyUVIslands(
	const FString& MeshPath,
	int32 LODIndex,
	int32 ChannelIndex)
{
	TArray<FUVIslandInfo> Out;
	UStaticMesh* StaticMesh = LoadStaticMeshAsset(MeshPath);
	if (!StaticMesh) return Out;

	FMeshDescription* MeshDesc = GetStaticMeshDescription(StaticMesh, LODIndex);
	if (!MeshDesc) return Out;

	FStaticMeshConstAttributes Attrs(*MeshDesc);
	if (ChannelIndex < 0 || ChannelIndex >= Attrs.GetVertexInstanceUVs().GetNumChannels())
	{
		return Out;
	}

	FIslandBuild Build;
	BuildIslands(*MeshDesc, ChannelIndex, Build);

	const auto& UVs = Attrs.GetVertexInstanceUVs();
	const auto& Positions = Attrs.GetVertexPositions();
	const auto& Normals = Attrs.GetVertexInstanceNormals();

	const int32 IslandCount = Build.RootToIslandId.Num();
	Out.SetNum(IslandCount);
	TArray<int32> WorldSampleCount;
	WorldSampleCount.SetNumZeroed(IslandCount);
	TArray<FBox2f> Bounds;
	Bounds.Init(FBox2f(ForceInit), IslandCount);
	TArray<FVector> WorldCenters;
	WorldCenters.SetNumZeroed(IslandCount);
	TArray<FVector> NormalSums;
	NormalSums.SetNumZeroed(IslandCount);

	// Per-VI accumulation
	for (int32 Local = 0; Local < Build.OrderedVIs.Num(); ++Local)
	{
		const int32 IslandId = Build.IslandIdByLocal[Local];
		FUVIslandInfo& Info = Out[IslandId];
		Info.IslandId = IslandId;
		++Info.VertexInstanceCount;
		const FVertexInstanceID VI = Build.OrderedVIs[Local];
		const FVector2f UV = UVs.Get(VI, ChannelIndex);
		Bounds[IslandId] += UV;

		const FVertexID V = MeshDesc->GetVertexInstanceVertex(VI);
		WorldCenters[IslandId] += FVector(Positions[V]);
		NormalSums[IslandId] += FVector(Normals[VI]);
		++WorldSampleCount[IslandId];
	}

	// Per-triangle accumulation (count + UV area)
	TArray<int32> TriCount;
	TriCount.SetNumZeroed(IslandCount);
	TArray<float> AreaSum;
	AreaSum.SetNumZeroed(IslandCount);
	for (FTriangleID TID : MeshDesc->Triangles().GetElementIDs())
	{
		TArrayView<const FVertexInstanceID> VIs = MeshDesc->GetTriangleVertexInstances(TID);
		const int32 IslandId = Build.IslandIdByLocal[Build.VIToLocal[VIs[0]]];
		++TriCount[IslandId];
		const FVector2f UV0 = UVs.Get(VIs[0], ChannelIndex);
		const FVector2f UV1 = UVs.Get(VIs[1], ChannelIndex);
		const FVector2f UV2 = UVs.Get(VIs[2], ChannelIndex);
		const FVector2f E1 = UV1 - UV0;
		const FVector2f E2 = UV2 - UV0;
		AreaSum[IslandId] += 0.5f * FMath::Abs(E1.X * E2.Y - E1.Y * E2.X);
	}

	for (int32 i = 0; i < IslandCount; ++i)
	{
		FUVIslandInfo& Info = Out[i];
		Info.TriangleCount = TriCount[i];
		if (Bounds[i].bIsValid)
		{
			Info.MinU = Bounds[i].Min.X;
			Info.MinV = Bounds[i].Min.Y;
			Info.MaxU = Bounds[i].Max.X;
			Info.MaxV = Bounds[i].Max.Y;
		}
		Info.UVArea = AreaSum[i];
		const int32 NSamples = WorldSampleCount[i];
		if (NSamples > 0)
		{
			Info.WorldCenter = WorldCenters[i] / static_cast<double>(NSamples);
			Info.AverageNormal = (NormalSums[i] / static_cast<double>(NSamples)).GetSafeNormal();
		}
	}

	return Out;
}

FUVMappingResult UUVMappingService::TransformUVIsland(
	const FString& MeshPath,
	int32 LODIndex,
	int32 ChannelIndex,
	int32 IslandId,
	float ScaleU, float ScaleV,
	float RotationDegrees,
	float OffsetU, float OffsetV)
{
	VIBEUE_REFUSE_ASSET_WRITE_DURING_PIE("UVMappingService.transform_uv_island");
	UStaticMesh* StaticMesh = LoadStaticMeshAsset(MeshPath);
	if (!StaticMesh) return MakeFailure(MeshPath, TEXT("StaticMesh not found"));

	FMeshDescription* MeshDesc = GetStaticMeshDescription(StaticMesh, LODIndex);
	if (!MeshDesc) return MakeFailure(MeshPath, FString::Printf(TEXT("LOD %d has no mesh description"), LODIndex));

	FStaticMeshAttributes Attrs(*MeshDesc);
	if (ChannelIndex < 0 || ChannelIndex >= Attrs.GetVertexInstanceUVs().GetNumChannels())
	{
		return MakeFailure(MeshPath, FString::Printf(TEXT("Channel %d out of range"), ChannelIndex));
	}

	FIslandBuild Build;
	BuildIslands(*MeshDesc, ChannelIndex, Build);

	const int32 IslandCount = Build.RootToIslandId.Num();
	if (IslandId < 0 || IslandId >= IslandCount)
	{
		return MakeFailure(MeshPath, FString::Printf(
			TEXT("IslandId %d out of range; mesh has %d islands"), IslandId, IslandCount));
	}

	const float CosR = FMath::Cos(FMath::DegreesToRadians(RotationDegrees));
	const float SinR = FMath::Sin(FMath::DegreesToRadians(RotationDegrees));

	StaticMesh->Modify();
	auto UVs = Attrs.GetVertexInstanceUVs();

	int32 Touched = 0;
	for (int32 Local = 0; Local < Build.OrderedVIs.Num(); ++Local)
	{
		if (Build.IslandIdByLocal[Local] != IslandId) continue;
		const FVertexInstanceID VI = Build.OrderedVIs[Local];
		FVector2f UV = UVs.Get(VI, ChannelIndex);
		ApplyAffine(UV, ScaleU, ScaleV, CosR, SinR, OffsetU, OffsetV);
		UVs.Set(VI, ChannelIndex, UV);
		++Touched;
	}

	if (Touched == 0)
	{
		return MakeFailure(MeshPath, FString::Printf(TEXT("Island %d has no vertex instances"), IslandId));
	}

	CommitStaticMeshDescription(StaticMesh, LODIndex);
	return MakeSuccess(MeshPath, FString::Printf(
		TEXT("Transformed %d vertex instances in island %d on LOD %d ch %d (scale %.2f,%.2f rot %.1f offset %.2f,%.2f)"),
		Touched, IslandId, LODIndex, ChannelIndex, ScaleU, ScaleV, RotationDegrees, OffsetU, OffsetV));
}

// =================================================================
// Visualize
// =================================================================

namespace
{
	static void DrawPixel(TArray<FColor>& Pixels, int32 W, int32 H, int32 X, int32 Y, FColor Color)
	{
		if (X < 0 || X >= W || Y < 0 || Y >= H) return;
		Pixels[Y * W + X] = Color;
	}

	static void DrawLine(TArray<FColor>& Pixels, int32 W, int32 H, int32 X0, int32 Y0, int32 X1, int32 Y1, FColor Color)
	{
		// Bresenham
		int32 DX = FMath::Abs(X1 - X0);
		int32 DY = -FMath::Abs(Y1 - Y0);
		int32 SX = X0 < X1 ? 1 : -1;
		int32 SY = Y0 < Y1 ? 1 : -1;
		int32 Err = DX + DY;
		while (true)
		{
			DrawPixel(Pixels, W, H, X0, Y0, Color);
			if (X0 == X1 && Y0 == Y1) break;
			const int32 E2 = 2 * Err;
			if (E2 >= DY) { Err += DY; X0 += SX; }
			if (E2 <= DX) { Err += DX; Y0 += SY; }
		}
	}

	static FIntPoint UVToPixelFit(const FVector2f& UV, int32 ImageSize, const FBox2f& Bounds, float Padding)
	{
		// Auto-fit: map [Bounds.Min, Bounds.Max] into [Padding*ImageSize, (1-Padding)*ImageSize].
		// V is flipped so that V=Bounds.Min.Y is at the bottom of the image.
		const FVector2f Extent = Bounds.GetSize();
		const float Inv = (Extent.X > KINDA_SMALL_NUMBER && Extent.Y > KINDA_SMALL_NUMBER) ? 1.0f : 0.0f;
		const float SafeX = (Extent.X > KINDA_SMALL_NUMBER) ? Extent.X : 1.0f;
		const float SafeY = (Extent.Y > KINDA_SMALL_NUMBER) ? Extent.Y : 1.0f;
		const float NormX = (UV.X - Bounds.Min.X) / SafeX;
		const float NormY = (UV.Y - Bounds.Min.Y) / SafeY;
		const float UseX = Padding + NormX * (1.0f - 2.0f * Padding);
		const float UseY = Padding + (1.0f - NormY) * (1.0f - 2.0f * Padding);
		const int32 X = FMath::Clamp(FMath::RoundToInt(UseX * (ImageSize - 1)), 0, ImageSize - 1);
		const int32 Y = FMath::Clamp(FMath::RoundToInt(UseY * (ImageSize - 1)), 0, ImageSize - 1);
		return FIntPoint(X, Y);
	}
}

FUVMappingResult UUVMappingService::ExportUVLayoutImage(
	const FString& MeshPath,
	int32 LODIndex,
	int32 ChannelIndex,
	const FString& OutputPath,
	int32 ImageSize)
{
	if (ImageSize < 256) ImageSize = 256;
	if (ImageSize > 4096) ImageSize = 4096;

	UStaticMesh* StaticMesh = LoadStaticMeshAsset(MeshPath);
	if (!StaticMesh) return MakeFailure(MeshPath, TEXT("StaticMesh not found"));

	FMeshDescription* MeshDesc = GetStaticMeshDescription(StaticMesh, LODIndex);
	if (!MeshDesc) return MakeFailure(MeshPath, FString::Printf(TEXT("LOD %d has no mesh description"), LODIndex));

	FStaticMeshConstAttributes Attrs(*MeshDesc);
	if (ChannelIndex < 0 || ChannelIndex >= Attrs.GetVertexInstanceUVs().GetNumChannels())
	{
		return MakeFailure(MeshPath, FString::Printf(TEXT("Channel %d out of range"), ChannelIndex));
	}

	// Compute auto-fit bounds: include all UVs, plus expand to at least cover [0,1] so the
	// unit-square reference grid stays visible even when UVs sit inside it.
	const auto& UVs = Attrs.GetVertexInstanceUVs();
	FBox2f Bounds(ForceInit);
	for (FVertexInstanceID VI : MeshDesc->VertexInstances().GetElementIDs())
	{
		Bounds += UVs.Get(VI, ChannelIndex);
	}
	if (!Bounds.bIsValid)
	{
		Bounds = FBox2f(FVector2f::ZeroVector, FVector2f(1.0f, 1.0f));
	}
	Bounds += FVector2f(0.0f, 0.0f);
	Bounds += FVector2f(1.0f, 1.0f);

	const float Padding = 0.04f; // 4% margin

	// Allocate background buffer.
	TArray<FColor> Pixels;
	Pixels.SetNumUninitialized(ImageSize * ImageSize);
	const FColor Bg(20, 20, 20, 255);
	for (FColor& P : Pixels) P = Bg;

	// Reference grid every 0.1 UV unit, only for grid lines that fall inside the bounds.
	const FColor GridColor(60, 60, 60, 255);
	const FColor UnitColor(120, 120, 120, 255); // emphasize the [0,1] frame
	const FVector2f Extent = Bounds.GetSize();
	const float Step = 0.1f;
	auto ToPixel = [&](float U, float V) { return UVToPixelFit(FVector2f(U, V), ImageSize, Bounds, Padding); };

	const int32 GridStartU = FMath::FloorToInt(Bounds.Min.X / Step);
	const int32 GridEndU   = FMath::CeilToInt (Bounds.Max.X / Step);
	const int32 GridStartV = FMath::FloorToInt(Bounds.Min.Y / Step);
	const int32 GridEndV   = FMath::CeilToInt (Bounds.Max.Y / Step);
	for (int32 g = GridStartU; g <= GridEndU; ++g)
	{
		const float U = g * Step;
		const FIntPoint A = ToPixel(U, Bounds.Min.Y);
		const FIntPoint B = ToPixel(U, Bounds.Max.Y);
		const bool bUnit = (g == 0 || g == 10);
		DrawLine(Pixels, ImageSize, ImageSize, A.X, A.Y, B.X, B.Y, bUnit ? UnitColor : GridColor);
	}
	for (int32 g = GridStartV; g <= GridEndV; ++g)
	{
		const float V = g * Step;
		const FIntPoint A = ToPixel(Bounds.Min.X, V);
		const FIntPoint B = ToPixel(Bounds.Max.X, V);
		const bool bUnit = (g == 0 || g == 10);
		DrawLine(Pixels, ImageSize, ImageSize, A.X, A.Y, B.X, B.Y, bUnit ? UnitColor : GridColor);
	}

	// Triangle outlines.
	const FColor TriColor(160, 220, 255, 255);
	for (FTriangleID TriID : MeshDesc->Triangles().GetElementIDs())
	{
		TArrayView<const FVertexInstanceID> VIs = MeshDesc->GetTriangleVertexInstances(TriID);
		const FIntPoint P0 = UVToPixelFit(UVs.Get(VIs[0], ChannelIndex), ImageSize, Bounds, Padding);
		const FIntPoint P1 = UVToPixelFit(UVs.Get(VIs[1], ChannelIndex), ImageSize, Bounds, Padding);
		const FIntPoint P2 = UVToPixelFit(UVs.Get(VIs[2], ChannelIndex), ImageSize, Bounds, Padding);
		DrawLine(Pixels, ImageSize, ImageSize, P0.X, P0.Y, P1.X, P1.Y, TriColor);
		DrawLine(Pixels, ImageSize, ImageSize, P1.X, P1.Y, P2.X, P2.Y, TriColor);
		DrawLine(Pixels, ImageSize, ImageSize, P2.X, P2.Y, P0.X, P0.Y, TriColor);
	}

	// Encode and save.
	IImageWrapperModule& ImageWrapperModule = FModuleManager::LoadModuleChecked<IImageWrapperModule>(TEXT("ImageWrapper"));
	TSharedPtr<IImageWrapper> Wrapper = ImageWrapperModule.CreateImageWrapper(EImageFormat::PNG);
	if (!Wrapper.IsValid())
	{
		return MakeFailure(MeshPath, TEXT("Failed to create PNG ImageWrapper"));
	}

	if (!Wrapper->SetRaw(Pixels.GetData(), Pixels.Num() * sizeof(FColor), ImageSize, ImageSize, ERGBFormat::BGRA, 8))
	{
		return MakeFailure(MeshPath, TEXT("ImageWrapper::SetRaw failed"));
	}

	const TArray64<uint8>& Compressed = Wrapper->GetCompressed(100);

	FString FinalPath = OutputPath;
	if (!FinalPath.EndsWith(TEXT(".png"), ESearchCase::IgnoreCase))
	{
		FinalPath = FPaths::ChangeExtension(FinalPath, TEXT(".png"));
	}

	if (!FFileHelper::SaveArrayToFile(Compressed, *FinalPath))
	{
		return MakeFailure(MeshPath, FString::Printf(TEXT("Failed to write PNG to %s"), *FinalPath));
	}

	return MakeSuccess(MeshPath, FinalPath);
}


// =================================================================
// Skeletal meshes: vertex colours into UV channels
// =================================================================

FUVMappingResult UUVMappingService::PackVertexColorsToUVs(
	const FString& MeshPath,
	int32 LODIndex,
	int32 RedGreenChannel,
	int32 BlueAlphaChannel,
	bool bOverwrite)
{
	if (!IsInGameThread())
	{
		return MakeFailure(MeshPath, TEXT("Must be called on the game thread"));
	}

	VIBEUE_REFUSE_ASSET_WRITE_DURING_PIE("UVMappingService.pack_vertex_colors_to_uvs");

	// A skeletal build keeps at most MAX_TEXCOORDS UV channels (FSkeletalMeshImportData::CreateFromMeshDescription
	// clamps NumTexCoords), so a higher channel would be dropped from the render data and the Nanite build.
	const int32 MaxChannels = MAX_TEXCOORDS;
	for (const int32 Channel : {RedGreenChannel, BlueAlphaChannel})
	{
		if (Channel < -1 || Channel >= MaxChannels)
		{
			return MakeFailure(MeshPath, FString::Printf(
				TEXT("UV channel %d is out of range: skeletal meshes keep UV channels 0-%d (-1 skips a pair)"),
				Channel, MaxChannels - 1));
		}
	}
	if (RedGreenChannel < 0 && BlueAlphaChannel < 0)
	{
		return MakeFailure(MeshPath, TEXT("Both channels are -1: nothing to pack"));
	}
	if (RedGreenChannel == BlueAlphaChannel)
	{
		return MakeFailure(MeshPath, FString::Printf(
			TEXT("RedGreenChannel and BlueAlphaChannel are both UV%d: give each pair its own channel"),
			RedGreenChannel));
	}

	UObject* Loaded = VibeUE::LoadAssetAnyState(MeshPath);
	USkeletalMesh* Mesh = Cast<USkeletalMesh>(Loaded);
	if (!Mesh)
	{
		return MakeFailure(MeshPath, Loaded
			? FString::Printf(TEXT("%s is a %s, not a SkeletalMesh"), *MeshPath, *Loaded->GetClass()->GetName())
			: FString(TEXT("SkeletalMesh not found")));
	}

	// Finish pending compilation for this mesh and any dependent assets (e.g. a Nanite assembly reading this
	// mesh's description on a worker thread), as USkeletalMesh::PreEditChange does.
	FAssetCompilingManager::Get().FinishCompilationForObjects({Mesh});

	const int32 NumLODs = Mesh->GetLODNum();
	if (LODIndex < -1 || LODIndex >= NumLODs)
	{
		return MakeFailure(MeshPath, FString::Printf(
			TEXT("LOD %d is out of range: the mesh has %d LODs (-1 = every LOD)"), LODIndex, NumLODs));
	}
	TArray<int32> LODs;
	TArray<FString> SkippedGenerated;
	TArray<FString> SkippedNoDesc;
	const int32 FirstLOD = LODIndex < 0 ? 0 : LODIndex;
	const int32 EndLOD = LODIndex < 0 ? NumLODs : LODIndex + 1;
	for (int32 LOD = FirstLOD; LOD < EndLOD; ++LOD)
	{
		// Mirror FLODUtilities::StripLODGeometry (LODUtilities.cpp:4488-4493): a LOD with reduction active from an
		// earlier LOD is generated from that LOD, even before it has been simplified: the next build of the base
		// LOD regenerates it (USkeletalMesh::BuildLODModel, SkeletalMesh.cpp:7145-7147), replacing what was
		// written. Inline reduction (BaseLOD == LOD) reduces the LOD's own mesh description, so it stays writable.
		const bool bIsGenerated = Mesh->IsReductionActive(LOD) && Mesh->GetReductionSettings(LOD).BaseLOD < LOD;
		if (bIsGenerated)
		{
			if (LODIndex >= 0)
			{
				const int32 BaseLOD = Mesh->GetReductionSettings(LOD).BaseLOD;
				return MakeFailure(MeshPath, FString::Printf(
					TEXT("LOD %d is generated by reduction from LOD %d; pack LOD %d instead"),
					LOD, BaseLOD, BaseLOD));
			}
			SkippedGenerated.Add(FString::FromInt(LOD));
		}
		else if (!Mesh->HasMeshDescription(LOD))
		{
			if (LODIndex >= 0)
			{
				return MakeFailure(MeshPath, FString::Printf(
					TEXT("LOD %d has no mesh description to write"), LOD));
			}
			SkippedNoDesc.Add(FString::FromInt(LOD));
		}
		else
		{
			LODs.Add(LOD);
		}
	}
	if (LODs.IsEmpty())
	{
		if (!SkippedGenerated.IsEmpty() && !SkippedNoDesc.IsEmpty())
		{
			return MakeFailure(MeshPath, FString::Printf(
				TEXT("No LOD has an editable mesh description (generated LODs [%s]; "
					"LODs without a mesh description [%s])"),
				*FString::Join(SkippedGenerated, TEXT(", ")),
				*FString::Join(SkippedNoDesc, TEXT(", "))));
		}
		if (!SkippedGenerated.IsEmpty())
		{
			return MakeFailure(MeshPath, FString::Printf(
				TEXT("No LOD has an editable mesh description (generated LODs [%s])"),
				*FString::Join(SkippedGenerated, TEXT(", "))));
		}
		return MakeFailure(MeshPath, TEXT("No LOD has a mesh description to write"));
	}
	if (!Mesh->GetHasVertexColors())
	{
		return MakeFailure(MeshPath, TEXT("The mesh has no vertex colours to pack"));
	}

	// Plan every LOD before the first write, so a refusal changes nothing.
	struct FLODPlan
	{
		int32 LOD = 0;
		FMeshDescription* Desc = nullptr;
		int32 OldChannels = 0;
		int32 NewChannels = 0;
		bool bAllOpaqueBlack = false;
	};
	TArray<FLODPlan> Plans;
	TArray<FString> Occupied;
	const int32 HighestTarget = FMath::Max(RedGreenChannel, BlueAlphaChannel);
	for (const int32 LOD : LODs)
	{
		FMeshDescription* Desc = Mesh->GetMeshDescription(LOD);
		if (!Desc)
		{
			return MakeFailure(MeshPath, FString::Printf(TEXT("LOD %d: its mesh description could not be read"), LOD));
		}
		FStaticMeshConstAttributes Attrs(*Desc);
		if (!Attrs.GetVertexInstanceColors().IsValid() || !Attrs.GetVertexInstanceUVs().IsValid())
		{
			return MakeFailure(MeshPath, FString::Printf(TEXT("LOD %d has no colour or UV attribute"), LOD));
		}
		const int32 OldChannels = Attrs.GetVertexInstanceUVs().GetNumChannels();
		for (const int32 Channel : {RedGreenChannel, BlueAlphaChannel})
		{
			if (Channel >= 0 && Channel < OldChannels)
			{
				Occupied.Add(FString::Printf(TEXT("LOD%d UV%d"), LOD, Channel));
			}
		}
		// UE treats a LOD whose triangle corners are all opaque black (0, 0, 0, 1) as having no vertex colours
		// and builds white (SkeletalMeshBuilder.cpp:312-320). The build reads colours through the triangles only
		// (SkeletalMeshLODImporterData.cpp:2887-2904, 2935-2940), so a vertex instance no triangle uses does not count.
		TVertexInstanceAttributesConstRef<FVector4f> Colors = Attrs.GetVertexInstanceColors();
		int32 NumCorners = 0;
		bool bHasNonBlack = false;
		for (const FTriangleID Triangle : Desc->Triangles().GetElementIDs())
		{
			for (const FVertexInstanceID VertexInstance : Desc->GetTriangleVertexInstances(Triangle))
			{
				++NumCorners;
				if (FLinearColor(Colors.Get(VertexInstance)) != FLinearColor::Black)
				{
					bHasNonBlack = true;
					break;
				}
			}
			if (bHasNonBlack)
			{
				break;
			}
		}
		const bool bAllOpaqueBlack = NumCorners > 0 && !bHasNonBlack;
		Plans.Add({LOD, Desc, OldChannels, FMath::Max(OldChannels, HighestTarget + 1), bAllOpaqueBlack});
	}
	if (!Occupied.IsEmpty() && !bOverwrite)
	{
		return MakeFailure(MeshPath, FString::Printf(
			TEXT("UV channels already in use: %s. Pass bOverwrite=true to replace them, or pick free channels"),
			*FString::Join(Occupied, TEXT(", "))));
	}

	// Open the undo transaction only after preflight passes, so a refusal never touches undo history.
	FScopedTransaction Transaction(NSLOCTEXT("VibeUE", "PackVertexColorsToUVs", "Pack Vertex Colors To UVs"));
	Mesh->Modify();

	// UV-only commit (SkeletalMesh.h:638-660): do not rebuild morph targets, skin weight profiles,
	// vertex attributes or vertex colour flags/GUIDs.
	USkeletalMesh::FCommitMeshDescriptionParams CommitParams;
	CommitParams.bUpdateMorphTargets = false;
	CommitParams.bUpdateSkinWeightProfiles = false;
	CommitParams.bUpdateVertexAttributes = false;
	CommitParams.bUpdateVertexColors = false;
	CommitParams.bMarkPackageDirty = true;

	TArray<FString> Written;
	TArray<FString> Created;
	TArray<FString> BlackAsWhite;
	for (const FLODPlan& Plan : Plans)
	{
		Mesh->ModifyMeshDescription(Plan.LOD);
		FStaticMeshAttributes Attrs(*Plan.Desc);
		TVertexInstanceAttributesRef<FVector2f> UVs = Attrs.GetVertexInstanceUVs();
		TVertexInstanceAttributesConstRef<FVector4f> Colors = Attrs.GetVertexInstanceColors();
		if (Plan.NewChannels > Plan.OldChannels)
		{
			UVs.SetNumChannels(Plan.NewChannels);
			for (int32 Channel = Plan.OldChannels; Channel < Plan.NewChannels; ++Channel)
			{
				if (Channel != RedGreenChannel && Channel != BlueAlphaChannel)
				{
					Created.Add(FString::Printf(TEXT("LOD%d UV%d"), Plan.LOD, Channel));
				}
			}
		}
		if (Plan.bAllOpaqueBlack)
		{
			BlackAsWhite.Add(FString::FromInt(Plan.LOD));
		}
		for (const FVertexInstanceID VertexInstance : Plan.Desc->VertexInstances().GetElementIDs())
		{
			// The bytes the non-Nanite build stores: QuantizeRound, no sRGB (ToFColor(false) in
			// FSkeletalMeshImportData::CreateFromMeshDescription), read back as byte / 255 by VertexColor.
			// All-opaque-black LODs build as white (SkeletalMeshBuilder.cpp:312-320).
			const FLinearColor Color = Plan.bAllOpaqueBlack
				? FLinearColor::White
				: FLinearColor(Colors.Get(VertexInstance)).QuantizeRound().ReinterpretAsLinear();
			if (RedGreenChannel >= 0)
			{
				UVs.Set(VertexInstance, RedGreenChannel, FVector2f(Color.R, Color.G));
			}
			if (BlueAlphaChannel >= 0)
			{
				UVs.Set(VertexInstance, BlueAlphaChannel, FVector2f(Color.B, Color.A));
			}
		}
		if (!Mesh->CommitMeshDescription(Plan.LOD, CommitParams))
		{
			Mesh->PostEditChange();
			return MakeFailure(MeshPath, FString::Printf(
				TEXT("Committing LOD %d failed after writing LODs [%s] (LOD %d's in-memory mesh description "
					"was already modified and the package may be dirty); no rollback"),
				Plan.LOD, *FString::Join(Written, TEXT(", ")), Plan.LOD));
		}
		Written.Add(FString::FromInt(Plan.LOD));
	}

	// CommitMeshDescription marked the package dirty; PostEditChange requests a rebuild of render data and Nanite.
	Mesh->PostEditChange();

	FString Message = FString::Printf(TEXT("Packed vertex colours on LODs [%s]:"), *FString::Join(Written, TEXT(", ")));
	if (RedGreenChannel >= 0)
	{
		Message += FString::Printf(TEXT(" RG -> UV%d"), RedGreenChannel);
	}
	if (BlueAlphaChannel >= 0)
	{
		Message += FString::Printf(TEXT(" BA -> UV%d"), BlueAlphaChannel);
	}
	Message += TEXT(" (8-bit, as the non-Nanite VertexColor node reads them)");
	if (!Occupied.IsEmpty())
	{
		Message += FString::Printf(TEXT("; replaced %s"), *FString::Join(Occupied, TEXT(", ")));
	}
	if (!Created.IsEmpty())
	{
		Message += FString::Printf(TEXT("; created zero-filled %s"), *FString::Join(Created, TEXT(", ")));
	}
	if (!BlackAsWhite.IsEmpty())
	{
		Message += FString::Printf(TEXT("; packed white for all-opaque-black LODs [%s] (UE builds them as white)"),
			*FString::Join(BlackAsWhite, TEXT(", ")));
	}
	if (!SkippedGenerated.IsEmpty())
	{
		Message += FString::Printf(TEXT("; skipped generated LODs [%s] (rebuilt from their source LOD)"),
			*FString::Join(SkippedGenerated, TEXT(", ")));
	}
	if (!SkippedNoDesc.IsEmpty())
	{
		Message += FString::Printf(TEXT("; skipped LODs without a mesh description [%s]"),
			*FString::Join(SkippedNoDesc, TEXT(", ")));
	}
	return MakeSuccess(MeshPath, Message);
}
